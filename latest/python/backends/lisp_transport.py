"""One request, one checked AutoLISP result; never infer success from CAD idle."""
from __future__ import annotations

import json
import time
import uuid


def validate_expression(expression):
    depth=0;quoted=False;escape=False;comment=False
    for char in expression:
        if comment:
            if char=='\n':comment=False
            continue
        if quoted:
            if escape:escape=False
            elif char=='\\':escape=True
            elif char=='"':quoted=False
        elif char==';':comment=True
        elif char=='"':quoted=True
        elif char=='(':depth+=1
        elif char==')':
            depth-=1
            if depth<0:raise ValueError('LISP括号不匹配；尚未派发表达式')
    if quoted or depth:raise ValueError('LISP括号或字符串未闭合；尚未派发表达式')


def run_lisp(doc, expression, active_document, *, timeout_s=8.0):
    validate_expression(expression)
    if int(doc.GetVariable('CMDACTIVE')):
        raise RuntimeError('AutoCAD命令未结束；尚未派发表达式')
    identity = str(doc.FullName or doc.Name)
    request_id = uuid.uuid4().hex
    prefix = 'CADMCP_' + request_id + '|'
    end = '|END_' + request_id
    saved = doc.GetVariable('USERS1')
    pending = prefix + 'PENDING'
    # All scratch symbols are lambda-local. Error and ordinary nil are distinct.
    wrapped = (
        '(progn (vl-load-com) ((lambda (/ cadmcp_result) '
        "(setq cadmcp_result (vl-catch-all-apply '(lambda () (progn "
        + expression + '\n)) nil)) '
        '(setvar "USERS1" (strcat ' + json.dumps(prefix)
        + ' (if (vl-catch-all-error-p cadmcp_result) '
        '(strcat "ERROR|" (vl-catch-all-error-message cadmcp_result)) '
        '(strcat "OK|" (vl-princ-to-string cadmcp_result))) '
        + json.dumps(end) + ')))) (princ))\n'
    )
    result = None
    failure = None
    try:
        doc.SetVariable('USERS1', pending)
        if doc.GetVariable('USERS1') != pending:
            raise RuntimeError('LISP结果通道初始化失败；尚未派发表达式')
        doc.SendCommand(wrapped)  # Never retry a possibly mutating expression.
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                raw = str(doc.GetVariable('USERS1'))
            except Exception:
                time.sleep(.02)
                continue
            if raw.startswith(prefix) and raw.endswith(end):
                payload = raw[len(prefix):-len(end)]
                if payload.startswith('ERROR|'):
                    raise RuntimeError('LISP执行失败: ' + payload[6:] + '; request_id=' + request_id)
                if not payload.startswith('OK|'):
                    raise RuntimeError('LISP结果状态无效；不能判断成功')
                if str(active_document().FullName or active_document().Name) != identity:
                    raise RuntimeError('LISP执行期间活动图纸改变；结果未交付，请检查原图纸')
                result = {'ok': True, 'expression': expression, 'result': payload[3:],
                          'request_id': request_id, 'verified': True}
                break
            time.sleep(.02)
        if result is None:
            raise RuntimeError('未收到本次LISP的完整结果；执行状态未知，请检查CAD，勿自动重试。request_id=' + request_id)
    except Exception as exc:
        failure = exc
    finally:
        try:
            doc.SetVariable('USERS1', saved)
            if doc.GetVariable('USERS1') != saved:
                raise RuntimeError('readback differs')
        except Exception as exc:
            raise RuntimeError('USERS1恢复失败；请检查CAD状态。' + (str(failure) if failure else '')) from exc
    if failure is not None:
        raise failure
    return result
