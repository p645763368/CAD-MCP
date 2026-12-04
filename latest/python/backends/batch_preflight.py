"""Load required native modules before the first step can edit a drawing."""
import json
import re

from cad_mcp_paths import native_dll
from backends.lisp_transport import run_lisp

ARCH = set('polyline_edit curve_split curve_join entity_stretch selection_polygon_exact layer_rename layer_merge dimension_edit dimension_arrange polyline_corner curve_trim curve_extend stretch_window entity_match_properties annotation_scales drawing_import_standards entity_modify_where entity_draw_order'.split())
PROJECT = set('entity_list drawing_understand viewport_set_scale viewport_delete dimension_chain boundary_workflow drawing_clean_lines drawing_flatten door_line_detect area_schedule'.split())
BUILDING = set('arch_grid grid_label grid_renumber parking_layout parking_row door_window_tag schedule_update area_schedule column_place beam_place wall_join ramp_draw stair_check'.split())


def check(tool_names):
    from backends import com_backend as com
    names=set(tool_names)
    requirements=[(dll,symbol) for group,dll,symbol in [
        (ARCH,'CadMcpArch2026V2Safe','MCPARCH2026V2SAFE'),
        (PROJECT,'CadMcpProjectFix2026V5','MCPPROJECTFIX2026V5'),
        (BUILDING,'CadMcpBuilding2026','MCPBUILDING2026')]
        if names & group]
    if not requirements:return {'ready':True,'modules':[]}
    doc=com._acad_doc()
    expression='(list '+' '.join('(if (member '+json.dumps(symbol)+' (atoms-family 1)) "ready" "missing")' for _,symbol in requirements)+')'
    result=run_lisp(doc,expression,com._acad_doc)
    states=re.findall(r'\b(ready|missing)\b',result['result'])
    if len(states)!=len(requirements):raise RuntimeError('无法读取原生模块就绪状态；未执行批次')
    rows=[{'module':dll,'status':state} for (dll,_),state in zip(requirements,states)]
    missing=next((dll for (dll,_),state in zip(requirements,states) if state=='missing'),None)
    if missing is None:return {'ready':True,'modules':rows}
    path=native_dll(missing)
    if not path.is_file():return {'ready':False,'status':'missing_file','modules':rows,'message':'原生模块文件缺失；请重新安装CAD-MCP。未执行批次。'}
    doc.SendCommand('(command "_.NETLOAD" '+json.dumps(str(path).replace('\\','/'))+')\n')
    return {'ready':False,'status':'waiting_for_load','modules':rows,
            'message':'已请求加载'+missing+'.dll；如有安全提示请核对后加载。未执行任何批次步骤，加载后重新调用。'}
