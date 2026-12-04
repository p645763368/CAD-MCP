using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Diagnostics;

namespace CadMcpProjectFix;

// Read-only, bounded snapshots. Database events invalidate even edits made by
// another plugin or by the user, including a change to a shared block definition.
internal static class SnapshotReader {
 sealed class Revision : IDisposable {
  public Database Owner;
  public long Value;
  public Revision(Database db) {
   Owner=db;
   db.ObjectModified += Changed;
   db.ObjectAppended += Changed;
   db.ObjectErased += Erased;
  }
  bool Relevant(DBObject obj)=>!obj.ObjectId.IsNull && (obj is Entity && obj is not Viewport || obj is BlockTableRecord || obj is LayerTableRecord || obj is TextStyleTableRecord || obj is DimStyleTableRecord || obj is DBDictionary || obj is Xrecord);
  void Changed(object sender,ObjectEventArgs e){if(Relevant(e.DBObject))Value++;}
  void Erased(object sender,ObjectErasedEventArgs e){if(Relevant(e.DBObject))Value++;}
  public void Dispose(){try{Owner.ObjectModified-=Changed;Owner.ObjectAppended-=Changed;Owner.ObjectErased-=Erased;}catch{} }
 }
 sealed class Snapshot {
  public required IntPtr DatabaseIdentity;
  public required string Token, Query;
  public long Revision;
  public DateTime Expires;
  public List<Dictionary<string,object?>> Rows = new();
  public List<object> Errors = new();
  public int Definitions, Visited;
  public long BuildMs;
 }
 static Revision? currentRevision;
 static Snapshot? cached;
 static SnapshotReader() {
  Autodesk.AutoCAD.ApplicationServices.Core.Application.DocumentManager.DocumentActivated += (_,e) => {
   if(currentRevision!=null && currentRevision.Owner.UnmanagedObject!=e.Document.Database.UnmanagedObject){cached=null;currentRevision.Dispose();currentRevision=null;}
  };
  Autodesk.AutoCAD.ApplicationServices.Core.Application.DocumentManager.DocumentToBeDestroyed += (_,e) => {
   if(currentRevision!=null && currentRevision.Owner.UnmanagedObject==e.Document.Database.UnmanagedObject){cached=null;currentRevision.Dispose();currentRevision=null;}
  };
 }
 public static void Ensure(string token,Database db){
  if(cached==null||currentRevision==null||cached.Token!=token||cached.DatabaseIdentity!=db.UnmanagedObject||cached.Revision!=currentRevision.Value||DateTime.UtcNow>cached.Expires)throw new ArgumentException("快照已改变；重新预览");
 }
 static string S(JsonElement a,string k,string fallback="") => a.TryGetProperty(k,out var v)&&v.ValueKind!=JsonValueKind.Null?v.GetString()??fallback:fallback;
 static bool B(JsonElement a,string k) => a.TryGetProperty(k,out var v)&&v.ValueKind==JsonValueKind.True;
 static int N(JsonElement a,string k,int fallback) => a.TryGetProperty(k,out var v)?v.GetInt32():fallback;
 static string Raw(JsonElement a,string k) => a.TryGetProperty(k,out var v)?v.GetRawText():"null";
 static double[] XY(Point3d p) => new[]{p.X,p.Y};
 static double Deg(double n) => n*180/Math.PI;
 public static object Read(JsonElement a,Database db,Transaction tr) {
  int offset=N(a,"offset",0),limit=N(a,"limit",100);
  if(offset<0||limit<1||limit>1000)throw new ArgumentException("Invalid page bounds");
  if(currentRevision==null||currentRevision.Owner.UnmanagedObject!=db.UnmanagedObject){currentRevision?.Dispose();currentRevision=new Revision(db);cached=null;}
  var revision=currentRevision;
  string query=string.Join("|",B(a,"include_blocks"),S(a,"type_filter").ToUpperInvariant(),S(a,"layer_filter").ToUpperInvariant(),Raw(a,"fields"),Raw(a,"region"));
  string token=S(a,"snapshot_token");Snapshot snap;
  bool reused=token!="";
  if(reused) {
   snap=cached??throw new ArgumentException("快照不存在；请重新读取第一页");
   if(snap.Token!=token||snap.Query!=query||snap.DatabaseIdentity!=db.UnmanagedObject||snap.Revision!=revision.Value||DateTime.UtcNow>snap.Expires)
    throw new ArgumentException($"快照过期、图纸/查询已改变；请重新读取第一页 (revision {snap.Revision}/{revision.Value}, query_match={snap.Query==query}, token_match={snap.Token==token})");
  } else {
   if(offset!=0)throw new ArgumentException("首次快照读取须offset=0；后续分页传snapshot_token");
   var watch=Stopwatch.StartNew();
   snap=new Snapshot{DatabaseIdentity=db.UnmanagedObject,Token=Guid.NewGuid().ToString("N"),Query=query,Revision=revision.Value,Expires=DateTime.UtcNow.AddMinutes(5)};
   Build(a,db,tr,snap,watch);
   if(revision.Value!=snap.Revision)throw new InvalidOperationException("图纸在读取期间改变；未发布快照");
   snap.BuildMs=watch.ElapsedMilliseconds;cached=snap;
  }
  var rows=snap.Rows.Skip(offset).Take(limit).ToList();
  return new {ok=true,rows,total=snap.Rows.Count,errors=snap.Errors,complete=snap.Errors.Count==0,snapshot=true,snapshot_token=snap.Token,
   revision=snap.Revision,snapshot_reused=reused,definition_count=snap.Definitions,visited=snap.Visited,build_ms=snap.BuildMs,coordinate_system="WCS_XY",nested_handles="path identifiers are read-only; not valid mutation handles"};
 }
 static void Build(JsonElement a,Database db,Transaction tr,Snapshot snap,Stopwatch watch) {
  var fields=a.TryGetProperty("fields",out var fs)&&fs.ValueKind==JsonValueKind.Array?fs.EnumerateArray().Select(x=>x.GetString()!).ToHashSet():null;
  bool Want(string key)=>fields==null||fields.Contains("properties")||fields.Contains("properties."+key);
  bool geometry=fields==null||fields.Any(x=>x.StartsWith("properties"));
  string filter=S(a,"type_filter").ToUpperInvariant(),layerFilter=S(a,"layer_filter");
  double[]? region=a.TryGetProperty("region",out var rg)&&rg.ValueKind==JsonValueKind.Array?rg.EnumerateArray().Select(x=>x.GetDouble()).ToArray():null;
  if(region!=null&&(region.Length!=4||region.Any(x=>!double.IsFinite(x))||region[0]>=region[2]||region[1]>=region[3]))throw new ArgumentException("region须为[xmin,ymin,xmax,ymax]");
  var definitions=new Dictionary<ObjectId,ObjectId[]>();
  var stack=new HashSet<ObjectId>();
  ObjectId[] Members(ObjectId id) {
   if(!definitions.TryGetValue(id,out var ids)){ids=((BlockTableRecord)tr.GetObject(id,OpenMode.ForRead)).Cast<ObjectId>().ToArray();definitions[id]=ids;}
   return ids;
  }
  void Error(string path,string reason)=>snap.Errors.Add(new{path,reason});
  void Visit(Entity source,Matrix3d matrix,string prefix,string inheritedLayer,bool parentVisible,int depth) {
   if(++snap.Visited>200000||snap.Rows.Count>=100000||watch.Elapsed.TotalSeconds>25)throw new InvalidOperationException("读取超过上限；请缩小范围/类型或拆分任务");
   string handle=source.Handle.ToString(),path=prefix==""?handle:prefix+"/"+handle;
   string layer=source.Layer=="0"&&prefix!=""?inheritedLayer:source.Layer;
   bool visible=parentVisible&&source.Visible;
   if(source is BlockReference br&&B(a,"include_blocks")) {
    if(region!=null) {
     try {
      var bounds=br.GeometricExtents;bounds.TransformBy(matrix);
      if(bounds.MaxPoint.X<region[0]||bounds.MinPoint.X>region[2]||bounds.MaxPoint.Y<region[1]||bounds.MinPoint.Y>region[3])return;
     } catch(System.Exception ex) {Error(path,"block_bounds_unreadable:"+ex.Message);return;}
    }
    var record=(BlockTableRecord)tr.GetObject(br.BlockTableRecord,OpenMode.ForRead);
    if(record.IsFromExternalReference||record.IsFromOverlayReference){Error(path,"xref_not_expanded");return;}
    if(br.IsDynamicBlock||br is MInsertBlock){Error(path,"dynamic_or_array_block_not_expanded");return;}
    if(!br.ExtensionDictionary.IsNull&&((DBDictionary)tr.GetObject(br.ExtensionDictionary,OpenMode.ForRead)).Contains("ACAD_FILTER")){Error(path,"clipped_block_not_expanded");return;}
    if(depth>=16||!stack.Add(br.BlockTableRecord)){Error(path,"recursive_or_deep_block");return;}
    try {
     var next=matrix*br.BlockTransform;
     foreach(var id in Members(br.BlockTableRecord))if(tr.GetObject(id,OpenMode.ForRead) is Entity child)Visit(child,next,path,layer,visible,depth+1);
     // Attributes already use the reference's owner coordinates.
     foreach(ObjectId id in br.AttributeCollection)if(tr.GetObject(id,OpenMode.ForRead) is Entity attribute)Visit(attribute,matrix,path,layer,visible,depth+1);
    } finally {stack.Remove(br.BlockTableRecord);}
    return;
   }
   string type=source.GetRXClass().Name.Replace("AcDb","").ToUpperInvariant();
   if(filter!=""&&filter!=type&&filter!=source.GetRXClass().DxfName&&!(filter=="DIMENSION"&&source is Dimension))return;
   if(layerFilter!=""&&!string.Equals(layer,layerFilter,StringComparison.OrdinalIgnoreCase))return;
   Entity? transformed=null;
   try {
    Entity e=source;
    if(prefix!=""&&(geometry||region!=null)){transformed=source.GetTransformedCopy(matrix);e=transformed;}
    var p=new Dictionary<string,object?>();
    void Put(string key,object? value){if(Want(key))p[key]=value;}
    if(region!=null||Want("bounding_box")) {
     var ext=e.GeometricExtents;
     if(region!=null&&(ext.MaxPoint.X<region[0]||ext.MinPoint.X>region[2]||ext.MaxPoint.Y<region[1]||ext.MinPoint.Y>region[3]))return;
     Put("bounding_box",new{min=XY(ext.MinPoint),max=XY(ext.MaxPoint)});
    }
    if(geometry) switch(e) {
     case Line x:Put("start",XY(x.StartPoint));Put("end",XY(x.EndPoint));Put("start_z",x.StartPoint.Z);Put("end_z",x.EndPoint.Z);Put("thickness",x.Thickness);Put("normal",new[]{x.Normal.X,x.Normal.Y,x.Normal.Z});Put("length",x.Length);break;
     case Polyline x:
      if(Math.Abs(Math.Abs(x.Normal.Z)-1)>1e-8)throw new ArgumentException("tilted_polyline_not_supported");
      Put("points",Enumerable.Range(0,x.NumberOfVertices).Select(i=>XY(x.GetPoint3dAt(i))).ToArray());Put("bulges",Enumerable.Range(0,x.NumberOfVertices).Select(i=>x.GetBulgeAt(i)*(x.Normal.Z<0?-1:1)).ToArray());Put("closed",x.Closed);Put("elevation",x.GetPoint3dAt(0).Z);Put("length",x.Length);break;
     case Circle x:
      if(Math.Abs(Math.Abs(x.Normal.Z)-1)>1e-8)throw new ArgumentException("tilted_circle_not_supported");
      Put("center",XY(x.Center));Put("radius",x.Radius);Put("elevation",x.Center.Z);break;
     case Arc x:
      if(Math.Abs(Math.Abs(x.Normal.Z)-1)>1e-8)throw new ArgumentException("tilted_arc_not_supported");
      Put("center",XY(x.Center));Put("radius",x.Radius);Put("start_point",XY(x.StartPoint));Put("end_point",XY(x.EndPoint));Put("start_angle",Deg(Math.Atan2(x.StartPoint.Y-x.Center.Y,x.StartPoint.X-x.Center.X)));Put("end_angle",Deg(Math.Atan2(x.EndPoint.Y-x.Center.Y,x.EndPoint.X-x.Center.X)));Put("ccw",x.Normal.Z>0);Put("length",x.Length);Put("elevation",x.Center.Z);break;
     case DBText x:Put("text",x.TextString);Put("insertion",XY(x.Position));Put("height",x.Height);Put("rotation",Deg(x.Rotation));break;
     case MText x:Put("text",x.Contents);Put("insertion",XY(x.Location));Put("char_height",x.TextHeight);Put("rotation",Deg(x.Rotation));break;
     case Hatch x:Put("area",x.Area);Put("loop_count",x.NumberOfLoops);break;
     case BlockReference x:Put("block_name",((BlockTableRecord)tr.GetObject(x.BlockTableRecord,OpenMode.ForRead)).Name);Put("insertion",XY(x.Position));break;
     default:throw new ArgumentException("geometry_not_supported:"+type);
    }
    if(prefix!=""){p["source_handle"]=handle;p["block_path"]=prefix;p["read_only_path"]=true;}
    snap.Rows.Add(new(){["handle"]=path,["type"]=type,["layer"]=layer,["color"]=(int)source.ColorIndex,["linetype"]=source.Linetype,["visible"]=visible,["properties"]=p});
   } catch(System.Exception ex){Error(path,ex.Message);} finally {transformed?.Dispose();}
  }
  foreach(var id in Members(SymbolUtilityServices.GetBlockModelSpaceId(db)))if(tr.GetObject(id,OpenMode.ForRead) is Entity e)Visit(e,Matrix3d.Identity,"","0",true,0);
  snap.Definitions=Math.Max(0,definitions.Count-1);
 }
}
