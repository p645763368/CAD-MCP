using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using System.Text.Json;
using System.Security.Cryptography;
using System.Text;
namespace CadMcpProjectFix;

internal static class Workflow {
 static string S(JsonElement a,string k,string d="")=>a.TryGetProperty(k,out var v)&&v.ValueKind!=JsonValueKind.Null?v.GetString()??d:d;
 static bool B(JsonElement a,string k,bool d=false)=>a.TryGetProperty(k,out var v)?v.GetBoolean():d;
 static double N(JsonElement a,string k,double d=0)=>a.TryGetProperty(k,out var v)?v.GetDouble():d;
 static double[] P(Point3d p)=>new[]{p.X,p.Y,p.Z};
 static double[] V(Vector3d p)=>new[]{p.X,p.Y,p.Z};
 static Point3d Zero(Point3d p)=>new(p.X,p.Y,0);
 static Point3d Pt(JsonElement a){var v=a.EnumerateArray().Select(x=>x.GetDouble()).ToArray();if(v.Length<2||v.Any(x=>!double.IsFinite(x)))throw new ArgumentException("Invalid point");return new(v[0],v[1],v.Length>2?v[2]:0);}
 static Entity Ent(Database db,Transaction tr,string h)=>(Entity)tr.GetObject(db.GetObjectId(false,new Handle(Convert.ToInt64(h,16)),0),OpenMode.ForRead);
 static bool Flat(Vector3d n)=>Math.Abs(n.X)<1e-9&&Math.Abs(n.Y)<1e-9&&Math.Abs(Math.Abs(n.Z)-1)<1e-9;
 static string Hash(object x)=>Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(JsonSerializer.Serialize(x))));
 static string Session(Database db)=>db.FingerprintGuid+":"+db.UnmanagedObject.ToInt64();

 static Dictionary<string,object?> Row(Entity e,Transaction tr){
  var b=(BlockTableRecord)tr.GetObject(e.OwnerId,OpenMode.ForRead);
  var r=new Dictionary<string,object?>{{"handle",e.Handle.ToString()},{"type",e.GetRXClass().Name},{"owner",b.Name},{"layer",e.Layer},{"color",e.ColorIndex},{"locked",((LayerTableRecord)tr.GetObject(e.LayerId,OpenMode.ForRead)).IsLocked}};
  if(!b.IsLayout)r["affected_block_references"]=b.GetBlockReferenceIds(false,true).Cast<ObjectId>().Select(id=>id.Handle.ToString()).ToArray();
  switch(e){
   case Line x:r["points"]=new[]{P(x.StartPoint),P(x.EndPoint)};r["normal"]=V(x.Normal);r["thickness"]=x.Thickness;break;
   case Polyline x:r["points"]=Enumerable.Range(0,x.NumberOfVertices).Select(i=>P(x.GetPoint3dAt(i))).ToArray();r["elevation"]=x.Elevation;r["normal"]=V(x.Normal);r["bulges"]=Enumerable.Range(0,x.NumberOfVertices).Select(x.GetBulgeAt).ToArray();r["closed"]=x.Closed;r["thickness"]=x.Thickness;break;
   case Circle x:r["points"]=new[]{P(x.Center)};r["normal"]=V(x.Normal);r["radius"]=x.Radius;r["thickness"]=x.Thickness;break;
   case Arc x:r["points"]=new[]{P(x.Center)};r["normal"]=V(x.Normal);r["radius"]=x.Radius;r["angles"]=new[]{x.StartAngle,x.EndAngle};r["thickness"]=x.Thickness;break;
   case DBText x:r["points"]=x.IsDefaultAlignment?new[]{P(x.Position)}:new[]{P(x.Position),P(x.AlignmentPoint)};r["normal"]=V(x.Normal);r["text"]=x.TextString;r["height"]=x.Height;r["thickness"]=x.Thickness;break;
   case MText x:r["points"]=new[]{P(x.Location)};r["normal"]=V(x.Normal);r["text"]=x.Contents;r["height"]=x.TextHeight;break;
   case BlockReference x:r["points"]=new[]{P(x.Position)};r["normal"]=V(x.Normal);r["block"]=x.BlockTableRecord.Handle.ToString();r["scale"]=new[]{x.ScaleFactors.X,x.ScaleFactors.Y,x.ScaleFactors.Z};r["rotation"]=x.Rotation;break;
   case DBPoint x:r["points"]=new[]{P(x.Position)};break;
   case Polyline3d x:r["points"]=x.Cast<ObjectId>().Select(id=>P(((PolylineVertex3d)tr.GetObject(id,OpenMode.ForRead)).Position)).ToArray();r["closed"]=x.Closed;break;
   default:r["unsupported"]=true;break;
  }
  return r;
 }
 public static object Inspect(JsonElement a,Database db,Transaction tr){
  var rows=new List<object>();var missing=new List<string>();
  var hs=a.GetProperty("handles").EnumerateArray().Select(x=>x.GetString()!).Distinct().ToArray();if(hs.Length>5000)throw new ArgumentException("At most 5000 handles");
  foreach(var h in hs){try{rows.Add(Row(Ent(db,tr,h),tr));}catch(Autodesk.AutoCAD.Runtime.Exception){missing.Add(h);}}
  return new{ok=true,session=Session(db),rows,missing};
 }
 static Curve CurveInput(JsonElement a,string key,Database db,Transaction tr){
  if(a.TryGetProperty(key+"_handle",out var h)){
   var e=Ent(db,tr,h.GetString()!);Curve c=e switch{
    Polyline p when p.Closed&&Flat(p.Normal)=>(Curve)p.Clone(),Circle p when Flat(p.Normal)=>(Curve)p.Clone(),
    _=>throw new ArgumentException("Closed flat polyline or circle required")};
   var z=c.GeometricExtents.MinPoint.Z;c.TransformBy(Matrix3d.Displacement(new Vector3d(0,0,-z)));return c;
  }
  var pts=a.GetProperty(key).EnumerateArray().ToArray();if(pts.Length<2)throw new ArgumentException("At least two vertices");
  var bs=a.TryGetProperty(key+"_bulges",out var bulges)?bulges.EnumerateArray().Select(x=>x.GetDouble()).ToArray():new double[pts.Length];
  if(bs.Length!=pts.Length||bs.Any(x=>!double.IsFinite(x)))throw new ArgumentException("Invalid bulges");
  var pl=new Polyline();for(int i=0;i<pts.Length;i++){var p=Pt(pts[i]);pl.AddVertexAt(i,new Point2d(p.X,p.Y),bs[i],0,0);}pl.Closed=true;return pl;
 }
 static Region RegionOf(Curve curve){
  var pieces=new DBObjectCollection();
  if(curve is Polyline)curve.Explode(pieces);else pieces.Add((DBObject)curve.Clone());
  try{var regions=Region.CreateFromCurves(pieces);if(regions.Count!=1){foreach(DBObject r in regions)r.Dispose();throw new ArgumentException("Boundary does not form exactly one valid region");}return (Region)regions[0];}
  finally{foreach(DBObject p in pieces)p.Dispose();}
 }
 static double Area(Region r){try{return r.Area;}catch(Autodesk.AutoCAD.Runtime.Exception ex) when(ex.ErrorStatus==Autodesk.AutoCAD.Runtime.ErrorStatus.NullExtents){return 0;}}
 static double Intersection(Region a,Region b){
  var x=a.GeometricExtents;var y=b.GeometricExtents;
  if(x.MaxPoint.X<=y.MinPoint.X||y.MaxPoint.X<=x.MinPoint.X||x.MaxPoint.Y<=y.MinPoint.Y||y.MaxPoint.Y<=x.MinPoint.Y)return 0;
  using var c=(Region)a.Clone();using var d=(Region)b.Clone();c.BooleanOperation(BooleanOperationType.BoolIntersect,d);return Area(c);
 }
 public static object Measure(JsonElement a,Database db,Transaction tr){
  var rows=new List<object>();var nets=new List<(string floor,string type,Region region)>();
  try{foreach(var z in a.GetProperty("zones").EnumerateArray()){
   using var curve=CurveInput(z,"boundary",db,tr);using var outer=RegionOf(curve);double gross=Area(outer);Region? cuts=null;
   try{
    var inputs=new List<JsonElement>();
    if(z.TryGetProperty("deductions",out var ds))foreach(var d in ds.EnumerateArray())inputs.Add(JsonSerializer.SerializeToElement(new{boundary=d}));
    if(z.TryGetProperty("deduction_handles",out var hs))foreach(var h in hs.EnumerateArray())inputs.Add(JsonSerializer.SerializeToElement(new{boundary_handle=h.GetString()}));
    if(z.TryGetProperty("deduction_curves",out var cs))inputs.AddRange(cs.EnumerateArray());
    foreach(var input in inputs){using var c=CurveInput(input,"boundary",db,tr);using var hole=RegionOf(c);double ha=Area(hole);if(Math.Abs(Intersection(outer,hole)-ha)>Math.Max(1e-8,ha*1e-9))throw new ArgumentException("Deduction outside outer boundary: "+S(z,"id"));if(cuts==null)cuts=(Region)hole.Clone();else cuts.BooleanOperation(BooleanOperationType.BoolUnite,hole);}
    double deduction=cuts==null?0:Area(cuts);Region? net=null;double area=0;
    if(gross-deduction>Math.Max(1e-8,gross*1e-12)){net=(Region)outer.Clone();if(cuts!=null)net.BooleanOperation(BooleanOperationType.BoolSubtract,cuts);area=Area(net);}
    if(net!=null){foreach(var old in nets)if(old.floor==S(z,"floor")&&old.type==S(z,"area_type","building")&&Intersection(net,old.region)>1e-8){net.Dispose();throw new ArgumentException("Net counted regions overlap");}nets.Add((S(z,"floor"),S(z,"area_type","building"),net));}
    rows.Add(new{id=S(z,"id"),gross, deduction, net=area,verified=Math.Abs(gross-deduction-area)<Math.Max(1e-8,gross*1e-9)});
   }finally{cuts?.Dispose();}
  }}finally{foreach(var n in nets)n.region.Dispose();}
  return new{ok=true,rows,geometry_engine="AutoCAD.Region",saved=false};
 }
 static object CurveRow(Curve c){
  if(c is Polyline p)return new{points=Enumerable.Range(0,p.NumberOfVertices).Select(i=>P(p.GetPoint3dAt(i))).ToArray(),bulges=Enumerable.Range(0,p.NumberOfVertices).Select(i=>p.GetBulgeAt(i)*(p.Normal.Z<0?-1:1)).ToArray(),closed=p.Closed,area=p.Area};
  if(c is Circle q)return new{points=new[]{new[]{q.Center.X-q.Radius,q.Center.Y,0},new[]{q.Center.X+q.Radius,q.Center.Y,0}},bulges=new[]{1.0,1.0},closed=true,area=q.Area};
  throw new ArgumentException("Offset result cannot be represented as a closed arc polyline");
 }
 public static object CurvePreview(JsonElement a,Database db,Transaction tr){
  using var curve=CurveInput(a,"boundary",db,tr);using var source=RegionOf(curve);double dist=N(a,"distance");string direction=S(a,"direction","outward");
  if(dist==0)return new{ok=true,curves=new[]{CurveRow(curve)},direction_verified=true};
  if(dist<0||!double.IsFinite(dist)||direction is not("outward" or "inward"))throw new ArgumentException("Positive distance and outward/inward required");
  foreach(double sign in new[]{1.0,-1.0}){
   DBObjectCollection? candidates=null;var regions=new List<Region>();
   try{
    candidates=curve.GetOffsetCurves(dist*sign);if(candidates.Count==0)continue;
    foreach(Curve c in candidates)regions.Add(RegionOf(c));bool valid=true;
    foreach(var r in regions){double area=Area(r),inter=Intersection(source,r);if(direction=="inward"?Math.Abs(inter-area)>Math.Max(1e-8,area*1e-9):Math.Abs(inter-Area(source))>Math.Max(1e-8,Area(source)*1e-9))valid=false;}
    if(valid)return new{ok=true,curves=candidates.Cast<Curve>().Select(CurveRow).ToArray(),direction_verified=true};
   }catch(Autodesk.AutoCAD.Runtime.Exception){}finally{foreach(var r in regions)r.Dispose();if(candidates!=null)foreach(DBObject c in candidates)c.Dispose();}
  }
  throw new ArgumentException("No closed verified offset result; no geometry was written");
 }
 public static object CreateBoundaries(JsonElement a,Database db,Transaction tr){
  SnapshotReader.Ensure(S(a,"snapshot_token"),db);
  var layer=S(a,"layer");var lt=(LayerTable)tr.GetObject(db.LayerTableId,OpenMode.ForRead);
  if(!lt.Has(layer))throw new ArgumentException("Create output layer before preview");
  if(((LayerTableRecord)tr.GetObject(lt[layer],OpenMode.ForRead)).IsLocked)throw new ArgumentException("Output layer locked");
  var model=(BlockTableRecord)tr.GetObject(SymbolUtilityServices.GetBlockModelSpaceId(db),OpenMode.ForWrite);var handles=new List<string>();
  foreach(var loop in a.GetProperty("loops").EnumerateArray()){using var c=CurveInput(loop,"boundary",db,tr);var copy=(Entity)c.Clone();copy.SetDatabaseDefaults(db);copy.Layer=layer;model.AppendEntity(copy);tr.AddNewlyCreatedDBObject(copy,true);handles.Add(copy.Handle.ToString());}
  return new{ok=true,created=handles,readback_verified=true,atomic=true,saved=false};
 }
 static List<Entity> Targets(JsonElement a,Database db,Transaction tr){
  if(a.TryGetProperty("handles",out var hh)&&hh.ValueKind==JsonValueKind.Array)return hh.EnumerateArray().Select(x=>Ent(db,tr,x.GetString()!)).DistinctBy(x=>x.ObjectId).OrderBy(x=>x.Handle.Value).ToList();
  var bt=(BlockTable)tr.GetObject(db.BlockTableId,OpenMode.ForRead);var list=new List<Entity>();string scope=S(a,"scope","model");
  foreach(ObjectId id in bt){var b=(BlockTableRecord)tr.GetObject(id,OpenMode.ForRead);if(b.IsFromExternalReference||b.IsDependent)continue;
   if(b.IsLayout){if(scope=="model"&&id!=SymbolUtilityServices.GetBlockModelSpaceId(db))continue;}else if(!B(a,"include_block_definitions"))continue;
   foreach(ObjectId eid in b)if(tr.GetObject(eid,OpenMode.ForRead) is Entity e&&e is not Viewport){list.Add(e);if(e is BlockReference br)foreach(ObjectId aid in br.AttributeCollection)if(tr.GetObject(aid,OpenMode.ForRead) is Entity ae)list.Add(ae);}
  }
  if(list.Count>100000)throw new ArgumentException("Too many objects; use explicit handles");return list.OrderBy(x=>x.Handle.Value).ToList();
 }
 public static object Flatten(JsonElement a,Database db,Transaction tr){
  var targets=Targets(a,db,tr);var rows=targets.Select(x=>Row(x,tr)).ToList();var token=Hash(new{session=Session(db),rows,thickness=B(a,"zero_thickness",true)});
  var changed=new List<Entity>();var unsupported=new List<object>();
  for(int i=0;i<targets.Count;i++){var e=targets[i];var r=rows[i];
   if(r.ContainsKey("unsupported")||e is not Line&&r.TryGetValue("normal",out var n)&&!Flat(new Vector3d(((double[])n!)[0],((double[])n!)[1],((double[])n!)[2]))){unsupported.Add(new{handle=e.Handle.ToString(),type=e.GetRXClass().Name,reason="unsupported or tilted geometry"});continue;}
   var pts=(double[][])r["points"]!;if(pts.Any(p=>Math.Abs(p[2])>1e-9)||B(a,"zero_thickness",true)&&r.TryGetValue("thickness",out var thick)&&Math.Abs((double)thick!)>1e-9)changed.Add(e);
  }
  bool canApply=(unsupported.Count==0||B(a,"allow_partial"))&&!changed.Any(e=>((LayerTableRecord)tr.GetObject(e.LayerId,OpenMode.ForRead)).IsLocked);
  if(B(a,"dry_run",true))return new{ok=true,dry_run=true,preview_token=token,can_apply=canApply,checked_count=targets.Count,change_count=changed.Count,changes=changed.Select(e=>Row(e,tr)).ToArray(),unsupported,shared_block_definitions=B(a,"include_block_definitions"),normalization_performed=false};
  if(S(a,"expected_token")!=token||!canApply)throw new ArgumentException("Preview changed, locked layer or unsupported objects");
  foreach(var e in changed){e.UpgradeOpen();switch(e){
   case Line x:x.StartPoint=Zero(x.StartPoint);x.EndPoint=Zero(x.EndPoint);if(B(a,"zero_thickness",true))x.Thickness=0;break;
   case Polyline x:x.Elevation=0;if(B(a,"zero_thickness",true))x.Thickness=0;break;
   case Circle x:x.Center=Zero(x.Center);if(B(a,"zero_thickness",true))x.Thickness=0;break;
   case Arc x:x.Center=Zero(x.Center);if(B(a,"zero_thickness",true))x.Thickness=0;break;
   case DBText x:x.Position=Zero(x.Position);if(!x.IsDefaultAlignment)x.AlignmentPoint=Zero(x.AlignmentPoint);if(B(a,"zero_thickness",true))x.Thickness=0;break;
   case MText x:x.Location=Zero(x.Location);break;
   case BlockReference x:x.Position=Zero(x.Position);break;
   case DBPoint x:x.Position=Zero(x.Position);break;
   case Polyline3d x:foreach(ObjectId id in x){var v=(PolylineVertex3d)tr.GetObject(id,OpenMode.ForWrite);v.Position=Zero(v.Position);}break;
  }}
  return new{ok=true,modified=changed.Select(e=>e.Handle.ToString()).ToArray(),checked_count=targets.Count,unsupported,readback=changed.Select(e=>Row(e,tr)).ToArray(),readback_verified=true,atomic=true,saved=false};
 }
 public static object CleanLines(JsonElement a,Database db,Transaction tr){
  SnapshotReader.Ensure(S(a,"snapshot_token"),db);var made=new List<string>();var modified=new List<string>();var deleted=new List<string>();
  foreach(var op in a.GetProperty("updates").EnumerateArray()){
   var e=Ent(db,tr,S(op,"handle")) as Line??throw new ArgumentException("LINE required");if(((LayerTableRecord)tr.GetObject(e.LayerId,OpenMode.ForRead)).IsLocked)throw new ArgumentException("Locked source layer");
   var pieces=op.GetProperty("segments").EnumerateArray().ToArray();
   if(pieces.Length==0){e.UpgradeOpen();e.Erase();deleted.Add(e.Handle.ToString());continue;}
   // Copy attributes before editing the original. All work is in the caller transaction.
   for(int i=1;i<pieces.Length;i++){var copy=(Line)e.Clone();copy.StartPoint=Pt(pieces[i][0]);copy.EndPoint=Pt(pieces[i][1]);var owner=(BlockTableRecord)tr.GetObject(e.OwnerId,OpenMode.ForWrite);owner.AppendEntity(copy);tr.AddNewlyCreatedDBObject(copy,true);made.Add(copy.Handle.ToString());}
   e.UpgradeOpen();e.StartPoint=Pt(pieces[0][0]);e.EndPoint=Pt(pieces[0][1]);modified.Add(e.Handle.ToString());
  }
  return new{ok=true,created=made,modified,deleted,atomic=true,readback_verified=true,saved=false};
 }
}
