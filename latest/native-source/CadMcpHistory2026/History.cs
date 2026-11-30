using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Runtime;
using System.IO;
using System.IO.Pipes;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.Json;
using System.Windows.Threading;
using AcApp = Autodesk.AutoCAD.ApplicationServices.Core.Application;
[assembly: ExtensionApplication(typeof(CadMcpHistory2026.History))]
namespace CadMcpHistory2026;

public sealed class History : IExtensionApplication {
    static Dispatcher? dispatcher;
    static readonly CancellationTokenSource stop = new();
    static Pending? pending;
    sealed class Pending {
        public required string Action;
        public required string Name;
        public required Document Document;
        public readonly TaskCompletionSource<object> Done = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public (string Hash,int Count) Before;
        public CommandEventHandler? Handler;
        public CommandEventHandler? FailureHandler;
    }
    public void Initialize() { dispatcher=Dispatcher.CurrentDispatcher; _=Task.Run(Serve); }
    public void Terminate() { stop.Cancel(); }
    static string PipeName => "CadMcpHistory-"+WindowsIdentity.GetCurrent().User!.Value+"-"+Environment.ProcessId;
    static async Task Serve() {
        while(!stop.IsCancellationRequested) {
            try {
                using var pipe=new NamedPipeServerStream(PipeName,PipeDirection.InOut,1,PipeTransmissionMode.Byte,PipeOptions.Asynchronous|PipeOptions.CurrentUserOnly);
                await pipe.WaitForConnectionAsync(stop.Token);
                using var reader=new StreamReader(pipe,Encoding.UTF8,false,4096,true);
                using var writer=new StreamWriter(pipe,new UTF8Encoding(false),4096,true) { AutoFlush=true };
                var line=await reader.ReadLineAsync(stop.Token);
                object result;
                if(line is null || line.Length>4096) result=new{ok=false,error="Invalid history request"};
                else {
                    try {
                        using var parsed=JsonDocument.Parse(line);var data=parsed.RootElement;var action=data.GetProperty("action").GetString();
                        if(action=="ping") result=new{ok=true,protocol=1,pid=Environment.ProcessId};
                        else if(action=="context") result=await Context();
                        else if(action!="undo"&&action!="redo") result=new{ok=false,error="Only undo and redo are supported"};
                        else result=await Queue(action!,data.GetProperty("document").GetString()??"",data.GetProperty("identity").GetInt32());
                    } catch(System.Exception ex) { result=new{ok=false,error=ex.Message}; }
                }
                await writer.WriteLineAsync(JsonSerializer.Serialize(result));
            } catch(OperationCanceledException) { break; }
            catch { await Task.Delay(200); }
        }
    }
    static async Task<object> Context() {
        var reply=new TaskCompletionSource<object>(TaskCreationOptions.RunContinuationsAsynchronously);
        _ = dispatcher!.BeginInvoke(new Action(()=> {
            try {
                var doc=AcApp.DocumentManager.MdiActiveDocument ?? throw new InvalidOperationException("No active drawing");
                reply.SetResult(new{ok=true,document=doc.Name,identity=System.Runtime.CompilerServices.RuntimeHelpers.GetHashCode(doc),pid=Environment.ProcessId});
            } catch(System.Exception ex) {reply.SetException(ex);}
        }));
        return await reply.Task.WaitAsync(TimeSpan.FromSeconds(5));
    }
    static async Task<object> Queue(string action,string name,int identity) {
        var accepted=new TaskCompletionSource<Pending>(TaskCreationOptions.RunContinuationsAsynchronously);
        _ = dispatcher!.BeginInvoke(new Action(()=> {
            try {
                var doc=AcApp.DocumentManager.MdiActiveDocument ?? throw new InvalidOperationException("No active drawing");
                if(!string.Equals(doc.Name,name,StringComparison.OrdinalIgnoreCase)||System.Runtime.CompilerServices.RuntimeHelpers.GetHashCode(doc)!=identity)
                    throw new InvalidOperationException("Active drawing changed; history not dispatched");
                if(pending is not null)throw new InvalidOperationException("Another history operation is pending");
                if(Convert.ToInt32(AcApp.GetSystemVariable("CMDACTIVE"))!=0)throw new InvalidOperationException("Finish the active AutoCAD command first");
                if((Convert.ToInt32(AcApp.GetSystemVariable("UNDOCTL"))&8)!=0)throw new InvalidOperationException("Finish the current undo group before undo/redo");
                var p=new Pending{Action=action,Name=name,Document=doc,Before=Snapshot(doc)};
                void Finished(bool completed, CommandEventArgs args) {
                    if(!args.GlobalCommandName.Equals(action=="undo"?"UNDO":"REDO",StringComparison.OrdinalIgnoreCase))return;
                    doc.CommandEnded-=p.Handler;doc.CommandCancelled-=p.FailureHandler;doc.CommandFailed-=p.FailureHandler;
                    try {
                        var after=Snapshot(doc);bool changed=p.Before.Hash!=after.Hash;
                        p.Done.TrySetResult(new{ok=completed&&changed,action,changed,verified=completed&&changed,document=doc.Name,
                            before_entities=p.Before.Count,after_entities=after.Count,before_state=p.Before.Hash,after_state=after.Hash,
                            status=!completed?"cancelled_or_failed":changed?"completed":"no_observable_change",
                            message=changed?"Native history completed and drawing state changed":"No observable drawing change; inspect history before retrying"});
                    } catch(System.Exception ex){p.Done.TrySetResult(new{ok=false,action,error=ex.Message});}
                    finally {if(pending==p)pending=null;}
                }
                p.Handler=(sender,args)=>Finished(true,args);
                p.FailureHandler=(sender,args)=>Finished(false,args);
                pending=p;doc.CommandEnded+=p.Handler;doc.CommandCancelled+=p.FailureHandler;doc.CommandFailed+=p.FailureHandler;
                accepted.SetResult(p);
                // Queue the actual native command, without a COM macro or wrapper command.
                // It remains bound to this document even if the user changes tabs.
                doc.SendStringToExecute(action=="undo"?"_.UNDO 1 ":"_.REDO ",true,false,false);
            } catch(System.Exception ex) {
                if(pending is not null){var p=pending;p.Document.CommandEnded-=p.Handler;p.Document.CommandCancelled-=p.FailureHandler;p.Document.CommandFailed-=p.FailureHandler;pending=null;p.Done.TrySetException(ex);}
                accepted.TrySetException(ex);
            }
        }));
        var request=await accepted.Task.WaitAsync(TimeSpan.FromSeconds(5));
        try {return await request.Done.Task.WaitAsync(TimeSpan.FromSeconds(30));}
        catch(TimeoutException){throw new InvalidOperationException("History completion unknown; the queued command may still complete. Inspect the drawing before another request");}
    }
    // Read-only database inspection; never SetVariable or open an object for write here.
    static (string Hash,int Count) Snapshot(Document doc) {
        var values=new List<string>();int count=0;
        using(var tr=doc.Database.TransactionManager.StartOpenCloseTransaction()) {
            var bt=(BlockTable)tr.GetObject(doc.Database.BlockTableId,OpenMode.ForRead);
            foreach(ObjectId id in bt) {
                var b=(BlockTableRecord)tr.GetObject(id,OpenMode.ForRead);
                if(b.IsFromExternalReference)continue;
                values.Add("BLOCK:"+b.Name);
                foreach(ObjectId eid in b) {
                    if(++count>100000)throw new InvalidOperationException("History verification limit:100000 local entities");
                    var e=tr.GetObject(eid,OpenMode.ForRead) as Entity;if(e is null)continue;
                    var row=new StringBuilder(e.Handle+":"+e.GetRXClass().Name+":"+e.Layer+":"+e.ColorIndex+":"+e.Linetype+":"+e.LineWeight);
                    try {var ext=e.GeometricExtents;row.Append(ext.MinPoint.ToString()).Append(ext.MaxPoint.ToString());} catch{}
                    if(e is Line l)row.Append(l.StartPoint.ToString()).Append(l.EndPoint.ToString());
                    if(e is DBText t)row.Append(t.TextString).Append(t.Position.ToString()).Append(t.Height).Append(t.Rotation);
                    if(e is MText mt)row.Append(mt.Contents).Append(mt.Location.ToString());
                    if(e is Polyline pl)for(int i=0;i<pl.NumberOfVertices;i++)row.Append(pl.GetPoint3dAt(i).ToString()).Append(pl.GetBulgeAt(i));
                    if(e is Dimension dm)row.Append(dm.DimensionText).Append(dm.DimensionStyle);
                    if(e is BlockReference br)row.Append(br.BlockTableRecord.Handle).Append(br.ScaleFactors.ToString()).Append(br.Rotation);
                    values.Add(row.ToString());
                }
            }
            var layers=(LayerTable)tr.GetObject(doc.Database.LayerTableId,OpenMode.ForRead);
            foreach(ObjectId id in layers){var l=(LayerTableRecord)tr.GetObject(id,OpenMode.ForRead);values.Add($"LAYER:{l.Name}:{l.Color.ColorIndex}:{l.IsOff}:{l.IsFrozen}:{l.IsLocked}:{l.LineWeight}");}
            tr.Commit(); // Complete the read transaction without an abort touching history.
        }
        using(var view=doc.Editor.GetCurrentView())values.Add($"VIEW:{view.CenterPoint}:{view.Height:R}:{view.Width:R}:{view.Target}:{view.ViewDirection}:{view.ViewTwist:R}");
        foreach(var name in new[]{"CLAYER","TEXTSTYLE","DIMSTYLE","LTSCALE","DIMSCALE","INSUNITS","CTAB"})values.Add(name+":"+AcApp.GetSystemVariable(name));
        values.Sort(StringComparer.Ordinal);
        return (Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(string.Join("\n",values)))),count);
    }
}
