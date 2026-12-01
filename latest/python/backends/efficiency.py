"""Explicit hatch spacing and bounded, view-checked window capture."""
import io
import math
import time


def spacing_units(spacing_mm, model_units, insunits):
    factors = {'mm': 1.0, 'cm': 10.0, 'm': 1000.0, 'inch': 25.4, 'ft': 304.8}
    declared = {1: 'inch', 2: 'ft', 4: 'mm', 5: 'cm', 6: 'm'}.get(insunits)
    units = model_units or declared
    if units not in factors:
        raise ValueError('未知图纸单位；请核对后指定model_units')
    if not math.isfinite(spacing_mm) or spacing_mm <= 0:
        raise ValueError('spacing_mm必须为正有限数')
    return spacing_mm / factors[units], units


def hatch_loop_count(entity, object_name):
    if object_name == 'AcDbHatch':
        try:
            return int(entity.NumberOfLoops)
        except Exception:
            return None
    if object_name in {'AcDbPolyline', 'AcDb2dPolyline', 'AcDb3dPolyline', 'AcDbCircle', 'AcDbEllipse', 'AcDbArc', 'AcDbSpline'}:
        return 1
    return None


def capture_view(com, window=None, restore_view=False, timeout=2.5):
    """Refresh, then require two matching captures and an unchanged view.

    Pixel stability is reported as stability, not proof of semantic correctness.
    No geometry/system-variable changes; a requested view restore is explicit.
    """
    doc = com._acad_doc()
    app = com._acad_app()
    identity = (str(doc.FullName or doc.Name), int(doc.HWND))
    def state():
        d = com._acad_doc()
        if (str(d.FullName or d.Name), int(d.HWND)) != identity:
            raise RuntimeError('Active document changed during screenshot; inspect current view')
        return {'center': list(d.GetVariable('VIEWCTR')), 'center_coordinate_system': 'UCS', 'height': float(d.GetVariable('VIEWSIZE')),
                'direction': list(d.GetVariable('VIEWDIR')), 'twist': float(d.GetVariable('VIEWTWIST')),
                'layout': str(d.GetVariable('CTAB')), 'viewport': int(d.GetVariable('CVPORT'))}
    if int(doc.GetVariable('CMDACTIVE')):
        raise RuntimeError('CAD命令未结束；未改变视图')
    before = state()
    if restore_view and (int(doc.GetVariable('PERSPECTIVE')) or abs(before['twist']) > 1e-9
                         or any(abs(a-b)>1e-9 for a,b in zip(before['direction'], [0,0,1]))):
        raise ValueError('restore_view当前仅支持无透视、无扭转的WCS俯视图；未改变视图')
    # VIEWCTR is expressed in the current UCS, not display DCS.
    restore_center = doc.Utility.TranslateCoordinates(com._apoint(*before['center']), 1, 0, False) if restore_view else None
    if restore_view and any(abs(a-b)>1e-9 for a,b in zip(doc.GetVariable('UCSXDIR'),[1,0,0])):
        raise ValueError('restore_view不支持旋转UCS；未改变视图')
    changed = False
    target = None
    started = time.monotonic()
    attempts = 0
    try:
        if window is None:
            app.ZoomExtents()
        else:
            x1,y1,x2,y2 = window
            if not all(math.isfinite(x) for x in window) or x1>=x2 or y1>=y2:
                raise ValueError('缩放范围须为有限数，且x1<x2、y1<y2')
            app.ZoomWindow(com._apoint(x1,y1), com._apoint(x2,y2))
        changed = True
        doc.Regen(0)
        app.Update()
        target = state()
        hwnd = com._find_autocad_hwnd()
        if hwnd is None:
            raise RuntimeError('AutoCAD window unavailable')
        # Synchronous paint requests plus the compositor fence; neither alone
        # is treated as proof that the next captured frame is up-to-date.
        com.win32gui.RedrawWindow(hwnd, None, None, 0x0001 | 0x0080 | 0x0100)
        import ctypes
        ctypes.windll.dwmapi.DwmFlush()
        previous = None
        while time.monotonic()-started < timeout:
            if state() != target:
                raise RuntimeError('View changed during screenshot; no stable image returned')
            png = com._capture_window(hwnd)
            attempts += 1
            if png is None:
                raise RuntimeError('Window capture failed')
            # Drop outer chrome and use a coarse image to tolerate cursor blink.
            with com.PILImage.open(io.BytesIO(png)) as image:
                image = image.convert('RGB')
                w,h = image.size
                pixels = image.crop((w//20,h//4,w*19//20,h*3//4)).resize((160,80)).tobytes()
            if previous is not None:
                difference = sum(abs(a-b)>12 for a,b in zip(previous,pixels))/len(pixels)
                if difference <= .001 and state() == target:
                    return {'png':png, 'document':identity[0], 'view':target,
                            'render_status':'stable_window_capture', 'capture_attempts':attempts,
                            'elapsed_ms':round((time.monotonic()-started)*1000), 'restored':restore_view}
            previous = pixels
            time.sleep(.08)
        raise RuntimeError('画面在限定时间内未稳定；未返回可能过期的截图')
    finally:
        if restore_view and changed:
            # Refuse to overwrite a user-initiated switch or different view.
            current = state()
            if target is not None and current != target:
                raise RuntimeError('View changed externally; automatic restoration skipped')
            pixels = doc.GetVariable('SCREENSIZE')
            width = before['height'] * pixels[0] / pixels[1]
            app.ZoomWindow(com._apoint(restore_center[0]-width/2,restore_center[1]-before['height']/2),
                           com._apoint(restore_center[0]+width/2,restore_center[1]+before['height']/2))
            doc.Regen(0)
            after = state()
            if (abs(after['height']-before['height'])>1e-7
                or any(abs(a-b)>1e-7 for a,b in zip(after['center'],before['center']))):
                raise RuntimeError('View restoration could not be verified')
