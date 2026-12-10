# -*- coding: utf-8 -*-
"""行内 Tool Gateway MCP 的本地 mock 服务（零依赖，仅用标准库）。

模拟行内接口：
    POST /EAGP.EAGP-AGENT.V-1.0/mcp?packageKey=xxx
    headers: agent-key / guwp-token / mcp-protocol-version / Content-Type
    body:    {"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
    resp:    {"jsonrpc":"2.0","id":2,"result":{"tools":[]}}

    body:    {"jsonrpc":"2.0","id":3,"method":"tools/call",
              "params":{"name":"HPBCqueryWeekMenu",
                        "arguments":{"partOrgId":"0000000011"}}}
    resp:    {"jsonrpc":"2.0","id":3,"result":{
                 "content":[{"type":"text","text":"{...业务数据 + TRAN_*...}"}],
                 "isError":false,
                 "structuredContent":{...同 content 文本解析后的对象...}}}

响应形状严格对齐行内 uat 网关实测样例（见 docx《行内工具网关接口例子》）：
``structuredContent`` 是**扁平**的业务报文（无 result/TransCode/sessionUser 外层）。

tools/call 的模拟数据在模块顶部的 `_TOOL_HANDLERS` / `_tool_*` 函数里改。

用法：
    python mock_jiaoxin_mcp.py [--host 0.0.0.0] [--port 8080]

启动后，别人把行内地址换成 http://<本机IP>:<端口> 即可，路径和
请求体保持一致。
示例：
curl --request POST `
  --url "http://localhost:8080/EAGP.EAGP-AGENT.V-1.0/mcp?packageKey=de3bd395546109607edf83e8366ff8a1" `
  --header "Content-Type: application/json" `
  --header "agent-key: b905e9a2-848c-4143-8585-af71ac31c6ac" `
  --header "guwp-token: 657327ab5ce3d5423cbd092aeb7d8986" `
  --header "mcp-protocol-version: 2025-03-26" `
  --data '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'


"""

import argparse
import json
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


def _now() -> str:
    """本地时间戳（毫秒精度），用于给每行日志打时间。"""
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def _log(message: str) -> None:
    """带时间戳打印一行日志；``flush=True`` 保证重定向到文件时实时可见。"""
    print(f"[{_now()}] {message}", flush=True)


#: 行内接口的路径（与 curl 里的 --url 一致）。
MCP_PATH = "/EAGP.EAGP-AGENT.V-1.0/mcp"

#: MCP 协议版本（与请求头 mcp-protocol-version 对应）。
PROTOCOL_VERSION = "2025-03-26"

#: 网关支持的协议版本；请求头 mcp-protocol-version 不在其中（或缺失）
#: 时返回 400 Unsupported protocol version。
SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-03-26")

#: 网关动态 token 占位符（与 src/jx_mcp/headers.py 的 GUWP_TOKEN_PLACEHOLDER 保持一致）。
#: 占位符不是有效凭证：未注入真实 token 时按「无有效凭证」处理 → 工具列表为空、
#: 工具调用正常返回空结果（**不报错**，与真实网关一致），避免「连上了但以为接好了」的误判。
GUWP_TOKEN_PLACEHOLDER = "__GUWP_TOKEN_DYNAMIC__"

#: tools/list 返回的工具列表。仅在携带**有效** guwp-token 时按 token 返回子集；
#: 缺 token 或仍是占位符时不报错，返回空 tools（网关按 token 区分用户）。
TOOLS = [
    # ── 真实工具 1：通勤班车查询（行内 uat 网关实测样例）──────────────────
    {
        "name": "HPBCqueryShuttleBusList",
        "description": (
            "员工需要查询公司通勤班车信息时调用本工具，起点终点标示sbCode固定为0，"
            "表示查询全部；根据返回的全量班车信息匹配与用户输入有关的起终点车次信息并回复。"
        ),
        "inputSchema": {
            "type": "object",
            "title": "queryShuttleBusList_REQ",
            "description": "查询班车信息接口",
            "apiVersion": "V-1.0",
            "properties": {
                "sbCode": {
                    "title": "起点终点标示",
                    "type": "string",
                    "description": "sbCode固定为0，表示查询全部",
                }
            },
            "required": [],
        },
        "outputSchema": {
            "type": "object",
            "title": "queryShuttleBusList_RSP",
            "description": "查询班车信息接口",
            "apiVersion": "V-1.0",
            "properties": {
                "shuttleBusList": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "sbStart": {"type": "string", "description": "班车起点"},
                            "sbEnd": {"type": "string", "description": "班车终点"},
                            "sbTime": {"type": "string", "description": "发车时间"},
                            "sbDriver": {"type": "string", "description": "班车司机"},
                            "sbCode": {"type": "string", "description": "起点终点标示"},
                            "sbDayCode": {
                                "type": "string",
                                "description": "工作日标示 0-工作日 1-周末",
                            },
                        },
                        "description": "一条班车信息",
                    },
                    "description": "班车信息",
                }
            },
            "required": [],
        },
        "enabled": True,
        "readOnly": "1",
    },
    # ── 真实工具 2：园区食堂周菜单（行内 uat 网关实测样例）────────────────
    {
        "name": "HPBCqueryWeekMenu",
        "description": "根据园区编号partOrgId获取某个园区的食堂菜单，目前仅支持查询交银大厦。",
        "inputSchema": {
            "type": "object",
            "title": "queryWeekMenu_REQ",
            "description": "每日食堂菜单查询",
            "apiVersion": "V-1.0",
            "properties": {
                "partOrgId": {
                    "type": "string",
                    "title": "园区编号",
                    "description": "0000000011-交银大厦；",
                }
            },
            "required": ["partOrgId"],
        },
        "outputSchema": {
            "type": "object",
            "title": "queryWeekMenu_RSP",
            "description": "食堂菜单返回",
            "apiVersion": "V-1.0",
            "properties": {
                "returnCode": {"description": "返回值", "type": "string"},
                "returnMSG": {"description": "错误码", "type": "string"},
                "weekMenuList": {
                    "type": ["object", "array"],
                    "description": "请求业务数据",
                },
                "rsvFld1": {"description": "保留域1", "type": "string"},
            },
            "required": [],
        },
        "enabled": True,
        "readOnly": "1",
    },
]


#: mock 的 TRACE_ID 自增序号（同进程内可读、可复现）
_TRACE_SEQ = 0


def _next_trace() -> tuple[str, str]:
    """生成一对 mock 的 ``(TRACE_NO, TRACE_ID)``（形状与行内网关一致）。"""
    global _TRACE_SEQ
    _TRACE_SEQ += 1
    return (
        f"catestore-uat-hpbc-ack-mock-{_TRACE_SEQ:010d}",
        f"0ceb1ddc.1.{_TRACE_SEQ}.MOCK",
    )


def _wrap_result(structured: dict) -> dict:
    """把业务报文包成 ``result``：``content`` 文本 + ``isError`` + ``structuredContent``。

    真实网关**没有**外层 ``result`` / ``TransCode`` / ``sessionUser`` 包装；
    ``content[0].text`` 是紧凑 JSON（无 ``", "`` / ``": "`` 空格），与真网关逐字符一致。
    """
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    structured, ensure_ascii=False, separators=(",", ":")
                ),
            }
        ],
        "isError": False,
        "structuredContent": structured,
    }


def _ok(payload: dict) -> dict:
    """成功报文：业务字段在前，``TRAN_SUCCESS:"1"`` 与 ``TRACE_*`` 在后。"""
    trace_no, trace_id = _next_trace()
    return _wrap_result(
        {
            **payload,
            "TRAN_SUCCESS": "1",
            "TRACE_NO": trace_no,
            "TRACE_ID": trace_id,
            "PROCESS_STATUS_CODE": "N",
            "BIZ_TRACE_NO": None,
        }
    )


#: 行内网关「必填参数为空」的业务错误码（真实样例：HPBCqueryWeekMenu 缺 partOrgId）
BIZ_ERROR_CODE_NOT_BLANK = "HPBCDC9001"


def _biz_error(
    message: str = "not-blank", code: str = BIZ_ERROR_CODE_NOT_BLANK
) -> dict:
    """业务失败报文——**``isError`` 仍为 ``false``**，失败靠 ``TRAN_SUCCESS:"0"``。

    真实样例（缺 ``partOrgId``）::

        {"TRAN_SUCCESS":"0","ERROR_MESSAGE":"not-blank",
         "TRACE_NO":"...","TRACE_ID":"...","PROCESS_STATUS_CODE":null,
         "ERROR_CODE":"HPBCDC9001","BIZ_TRACE_NO":null}

    所以客户端（agentscope）仍按"调用成功"处理，**是否失败由模型读报文判断**；
    mock 必须保持同一语义，否则测出来的行为与生产不一致。
    """
    trace_no, trace_id = _next_trace()
    return _wrap_result(
        {
            "TRAN_SUCCESS": "0",
            "ERROR_MESSAGE": message,
            "TRACE_NO": trace_no,
            "TRACE_ID": trace_id,
            "PROCESS_STATUS_CODE": None,
            "ERROR_CODE": code,
            "BIZ_TRACE_NO": None,
        }
    )


def _fail(message: str) -> dict:
    """mock **自身**异常时的兜底（``isError=True``）。

    真实网关的业务失败不会这样返回（它用 ``TRAN_SUCCESS:"0"``，见
    :func:`_biz_error`）；这里只用于 mock 内部未预期异常，避免静默吞掉。
    """
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _empty_result() -> dict:
    """构造「正常但空」的 ``tools/call`` 结果。

    真实网关对「无有效凭证 / 该用户看不到该工具」不报错：按 token 决定可见范围，
    看不到就只是没有内容返回（原因只写服务端日志，不进协议响应）。
    """
    return {"content": [], "isError": False}


# ── 真实数据（逐字取自行内 uat 网关返回样例）────────────────────────────────
#: 食堂周菜单：仅支持交银大厦（0000000011），一周 7 天。
_SUPPORTED_PARK = "0000000011"

_WEEK_MENU_LIST = [
    {
        "id": "1013034206", "partOrgId": "0000000011", "weekDay": "1",
        "time": "20261102000000",
        "breakfastPasta": "雪菜肉丝面|辣肉面|小云吞",
        "breakfastSnack": "梅干菜包|糖饺|南瓜蜂糕|陈皮蟹壳黄|油  条|粗粮刀切|豆  浆|豆  花|白煮蛋|白  粥|麦片粥",
        "lunchPasta": "面浇头", "lunchFeatures": "鲍鱼",
        "lunch": "湖南小炒肉|椒盐基围虾|黄豆芽油豆腐|番茄炒蛋|鱼香茄子|时令蔬菜|西湖牛肉羹|粗 粮",
        "dinner": "奥尔良炸鸡排|豆豉蒸皖鱼|雪菜炒鱿鱼|青椒土豆丝|四喜烤麸|时令蔬菜|天天例汤",
        "weekStartTime": "20261102000000", "weekEndTime": "20261108235959",
        "reserver1": None, "reserver2": None,
    },
    {
        "id": "1013034207", "partOrgId": "0000000011", "weekDay": "2",
        "time": "20261103000000",
        "breakfastPasta": "雪菜肉丝面|辣肉面|小云吞",
        "breakfastSnack": "香菇菜包|调理面包|苔条粢饭糕|老婆饼|油  条|粗粮刀切|豆  浆|豆  花|白煮蛋|白  粥|高粱米粥",
        "lunchPasta": "面浇头", "lunchFeatures": "鲍鱼",
        "lunch": "重庆鸡公煲|上海熏鱼|鱼香海带丝|青椒炒百叶|咸肉炖萝卜|时令蔬菜|咸菜鱼头豆腐汤|粗 粮",
        "dinner": "葱烤大排|红烧白果鱼|家常豆腐|蛤蜊炖蛋|花菜肉片|时令蔬菜|天天例汤",
        "weekStartTime": "20261102000000", "weekEndTime": "20261108235959",
        "reserver1": None, "reserver2": None,
    },
    {
        "id": "1013034208", "partOrgId": "0000000011", "weekDay": "3",
        "time": "20261104000000",
        "breakfastPasta": "雪菜肉丝面|辣肉面|小云吞",
        "breakfastSnack": "胶东大包|韭菜粉丝煎包|咖喱饺|绿豆糕|油饼|粗粮刀切|豆  浆|豆  花|白煮蛋|白  粥|山芋粥",
        "lunchPasta": "面浇头", "lunchFeatures": "鲍鱼",
        "lunch": "咖喱牛腩|香辣鮰鱼|雪菜烧蚕豆|青椒藕丝肉丝|臭干烧毛豆|时令蔬菜|西洋菜排骨汤|粗 粮",
        "dinner": "啤酒鸭腿|干烧仔鱼|香菇素鸡|糖醋虎皮椒|青椒银芽|时令蔬菜|天天例汤",
        "weekStartTime": "20261102000000", "weekEndTime": "20261108235959",
        "reserver1": None, "reserver2": None,
    },
    {
        "id": "1013034209", "partOrgId": "0000000011", "weekDay": "4",
        "time": "20261105000000",
        "breakfastPasta": "雪菜肉丝面|辣肉面|小云吞",
        "breakfastSnack": "荠菜肉包|锅贴|烧卖|巧克力蛋糕|油  条|粗粮刀切|豆  浆|豆  花|白煮蛋|白  粥|血糯米粥",
        "lunchPasta": "面浇头", "lunchFeatures": "鲍鱼",
        "lunch": "香酥鸭|老干妈烧带鱼|家常豆腐|花菜木耳肉皮|芹菜香干肉丝|时令蔬菜|番茄榨菜蛋汤|粗 粮",
        "dinner": "鱼香肉丝|酸菜龙利鱼|西葫芦炒菌菇|西芹肉片|麻婆豆腐|时令蔬菜|天天例汤",
        "weekStartTime": "20261102000000", "weekEndTime": "20261108235959",
        "reserver1": None, "reserver2": None,
    },
    {
        "id": "1013034210", "partOrgId": "0000000011", "weekDay": "5",
        "time": "20261106000000",
        "breakfastPasta": "雪菜肉丝面|辣肉面|小云吞",
        "breakfastSnack": "上海肉包|生煎|葡萄干面包|棉花杯|油  条|粗粮刀切|豆  浆|豆  花|白煮蛋|白  粥|赤豆粥",
        "lunchPasta": "面浇头", "lunchFeatures": "鲍鱼",
        "lunch": "红烧猪手|椒麻河鲫鱼|青椒土豆丝|香辣麻糊|葱油莴笋丝|时令蔬菜|虾皮冬瓜汤|粗 粮",
        "dinner": "毛豆烧鸡块|剁椒白水鱼|杠豆肉丝|萝卜干炒蛋|五香兰花干|时令蔬菜|天天例汤",
        "weekStartTime": "20261102000000", "weekEndTime": "20261108235959",
        "reserver1": None, "reserver2": None,
    },
    {
        "id": "1013034211", "partOrgId": "0000000011", "weekDay": "6",
        "time": "20261107000000",
        "breakfastPasta": "雪菜肉丝面|辣肉面|小云吞",
        "breakfastSnack": "上海肉包|蛋糕|手抓饼|蜂糕|油  条|粗粮刀切|豆  浆|豆  花|白煮蛋|白  粥|玉米粥",
        "lunchPasta": "面浇头", "lunchFeatures": "鲍鱼",
        "lunch": "香菇蒸鸡|苔条面拖黄鱼|山药肉片|开洋冬瓜|家常炒酱|时令蔬菜|天天列汤|粗 粮",
        "dinner": "茄汁排条|酸菜鳊鱼|干椒手包菜|剁椒芋艿|西葫芦肉片|时令蔬菜|天天例汤",
        "weekStartTime": "20261102000000", "weekEndTime": "20261108235959",
        "reserver1": None, "reserver2": None,
    },
    {
        "id": "1013034212", "partOrgId": "0000000011", "weekDay": "7",
        "time": "20261108000000",
        "breakfastPasta": "雪菜肉丝面|辣肉面|小云吞",
        "breakfastSnack": "肉包|葱油饼|红糖酥饼|五仁蜂糕|油  条|粗粮刀切|豆  浆|豆  花|白煮蛋|白  粥|小米粥",
        "lunchPasta": "面浇头", "lunchFeatures": "鲍鱼",
        "lunch": "红烧大肉|毛豆蒸黄鱼鲞|洋葱土豆片|西蓝花肉片|肉米海带丝|时令蔬菜|天天列汤|粗 粮",
        "dinner": "咸蛋蒸肉饼|红烧板鱼|肉米粉丝|番茄炒蛋|蚝油双菇|时令蔬菜|天天例汤",
        "weekStartTime": "20261102000000", "weekEndTime": "20261108235959",
        "reserver1": None, "reserver2": None,
    },
]

#: 全量班车（27 条，顺序与真实返回一致）：
#: (sbStart, sbEnd, sbTime, sbDriver, sbCode, sbDayCode)
_SHUTTLE_BUS_ROWS = (
    ("A地点", "C地点", "1025", "张三", "27", "0"),
    ("b", "E", "1026", "b", "16", "0"),
    ("b", "h", "1026", "b", "10", "0"),
    ("b", "m", "1026", "b", "11", "0"),
    ("b", "p", "1026", "b", "10", "0"),
    ("b", "Q", "1026", "b", "14", "0"),
    ("b", "R", "1026", "b", "17", "0"),
    ("b", "S", "1026", "b", "12", "0"),
    ("b", "T", "1026", "b", "18", "0"),
    ("b", "U", "1026", "b", "21", "0"),
    ("b", "UI", "1026", "b", "19", "0"),
    ("b", "W", "1026", "b", "15", "0"),
    ("b", "Y", "1026", "b", "20", "0"),
    ("B地点", "C地点", "1135", "张三", "28", "1"),
    ("交通银行", "中国银行", "1113", "aaa", "24", "0"),
    ("交银大厦", "金砖大厦", "0900", "李师傅", "25", "0"),
    ("卡园路1号门", "唐镇地铁\n", "1401", "007", "22", "0"),
    ("卡园路1号门", "顾唐路地铁", "1026", "b", "13", "0"),
    ("合肥", "武汉", "0916", "小飞侠", "26", "0"),
    ("唐镇地铁1号口", "卡园路交通银行张江园区", "1027", "a", "1", "0"),
    ("地球", "月球", "1025", "张三", "29", "0"),
    ("地球", "月球", "0925", "张三", "29", "1"),
    ("地球", "月球", "1025", "张三", "29", "1"),
    ("地铁站", "1号门", "0630", "李师傅", "23", "0"),
    ("陆家嘴", "卡园路", "1026", "n", "3", "0"),
    ("陆家嘴", "锦明大厦", "1026", "b", "4", "0"),
    ("顾唐路地铁2号口", "顾唐路地铁2号口阳光新业广场", "1026", "b", "5", "0"),
)

_SHUTTLE_BUS_LIST = [
    {
        "sbStart": start,
        "sbEnd": end,
        "sbTime": time,
        "sbDriver": driver,
        "sbCode": code,
        "sbDayCode": day,
    }
    for start, end, time, driver, code, day in _SHUTTLE_BUS_ROWS
]


# ── 工具实现 ────────────────────────────────────────────────────────────────
def _tool_hpbc_query_shuttle_bus_list(args: dict, header_token: str = "") -> dict:
    """模拟 HPBCqueryShuttleBusList：返回全量班车（sbCode 固定 0 = 查询全部）。

    ``header_token`` 仅为统一签名保留，未使用——这两个真实工具**不需要**
    ``guwpToken`` 入参（入参由模型按 schema 直接给）。
    """
    sb_code = str(args.get("sbCode") or "").strip()
    if not sb_code:
        # 真实网关行为：必填项为空 → 业务失败（isError 仍 false，TRAN_SUCCESS="0"）
        _log("[mock] HPBCqueryShuttleBusList 缺 sbCode → 返回业务错误 not-blank")
        return _biz_error()
    if sb_code != "0":
        _log(
            f"[mock] HPBCqueryShuttleBusList 收到 sbCode={sb_code!r}"
            f"（文档要求固定为 0 表示查询全部），仍按全量返回"
        )
    return _ok({"shuttleBusList": [dict(item) for item in _SHUTTLE_BUS_LIST]})


def _tool_hpbc_query_week_menu(args: dict, header_token: str = "") -> dict:
    """模拟 HPBCqueryWeekMenu：按园区编号返回一周菜单（目前仅支持交银大厦）。"""
    part_org_id = str(args.get("partOrgId") or "").strip()
    if not part_org_id:
        # 真实网关行为：必填项为空 → HPBCDC9001 / not-blank（isError 仍 false）
        _log("[mock] HPBCqueryWeekMenu 缺 partOrgId → 返回业务错误 not-blank")
        return _biz_error()
    if part_org_id != _SUPPORTED_PARK:
        _log(
            f"[mock] HPBCqueryWeekMenu partOrgId={part_org_id!r} 不在支持范围"
            f"（仅 {_SUPPORTED_PARK}），返回空菜单"
        )
        return _ok({"partOrgId": part_org_id, "weekMenuList": []})
    return _ok(
        {
            "partOrgId": part_org_id,
            "weekMenuList": [dict(record) for record in _WEEK_MENU_LIST],
        }
    )


#: tools/call 的工具名 -> 处理函数（与 TOOLS 里的 name 一一对应）。
#: 统一签名 (args, header_token)：header_token 为请求头 guwp-token，供需要
#: 核对"入参 token 与传输 token"的旧工具使用；这两个真实工具不使用。
_TOOL_HANDLERS = {
    "HPBCqueryShuttleBusList": _tool_hpbc_query_shuttle_bus_list,
    "HPBCqueryWeekMenu": _tool_hpbc_query_week_menu,
}

#: 按 ``guwp-token`` 模拟「不同用户可见不同工具集」。
#: 空 token / 占位符 → 空列表（与真实网关一致）；其余非空 token 默认可见全部工具。
TOKEN_TOOLSETS = {
    "token-none": [],
}


def _request_token(headers) -> str:
    """取请求头里的 guwp-token（去空白）。"""
    return (headers.get("guwp-token") or "").strip()


#: 请求期上下文头（与 src/jx_mcp/headers.py 的动态头对齐）：mock 只做观测，
#: 缺失时标 <missing>，用于确认框架是否按请求注入了会话/Agent/业务系统标识。
CONTEXT_HEADERS = ("session-id", "agent-id", "system")

#: 是否打印每次请求的完整 headers + body（由 ``--verbose`` 打开）。
#: 默认关闭：``tools/list`` 在每个推理步都会触发，全量打印会淹没关键信息。
VERBOSE = False

#: verbose 模式下需要打码的请求头（其余原样打印，便于核对 token 注入）
_SENSITIVE_HEADERS = ("authorization", "cookie")


def _dump_request(handler, raw: bytes) -> None:
    """打印一次请求的完整头与 body（仅 ``--verbose`` 生效）。"""
    if not VERBOSE:
        return
    headers = {}
    for key in handler.headers.keys():
        value = handler.headers.get(key) or ""
        if key.lower() in _SENSITIVE_HEADERS:
            value = _mask_token(value)
        headers[key] = value
    _log("[mock] ── REQUEST ─────────────────────────────────")
    _log(f"[mock] {handler.command} {handler.path}")
    _log(f"[mock] headers={json.dumps(headers, ensure_ascii=False)}")
    _log(f"[mock] body={raw.decode('utf-8', 'replace')}")


def _context_headers(headers) -> str:
    """把三个动态上下文头拼成一行，缺哪个就标 <missing>。"""
    parts = []
    for name in CONTEXT_HEADERS:
        value = (headers.get(name) or "").strip()
        parts.append(f"{name}={value or '<missing>'}")
    return " ".join(parts)


def _mask_token(token: str) -> str:
    """token 打码，日志里只留首尾各 4 位，避免明文落盘。"""
    if not token:
        return "<empty>"
    if len(token) <= 10:
        return token[:2] + "***" + token[-2:]
    return token[:4] + "***" + token[-4:]


def _is_valid_token(token: str) -> bool:
    """是否为可用于鉴权的真实 token：非空且不是占位符。"""
    return bool(token) and token != GUWP_TOKEN_PLACEHOLDER


def _visible_tools(token: str) -> list:
    """token -> 可见工具列表。

    空 token / 占位符均视为**无有效凭证** → 返回空列表（与真实网关一致）；
    其余按 ``TOKEN_TOOLSETS`` 取子集，未登记的真实 token 默认可见全部工具。
    """
    if not _is_valid_token(token):
        return []
    preset = TOKEN_TOOLSETS.get(token)
    return preset if preset is not None else TOOLS


class Handler(BaseHTTPRequestHandler):
    server_version = "MockJiaoxinMCP/1.0"

    def log_message(self, fmt, *args):
        try:
            msg = fmt % args
        except Exception:
            msg = fmt
        _log(f"[http] {self.client_address[0]} - {msg}")

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_tools_call(self, rpc_id, params: dict, token: str) -> dict:
        """分发 ``tools/call``，返回完整的 JSON-RPC 响应体。

        与真实网关对齐：
        - 未知工具                      -> JSON-RPC ``error`` (-32602)；
        - 无有效凭证 / 该用户看不到该工具 -> **正常返回**空结果（``isError=false``），
          原因只写服务端日志；
        - 工具真实执行（含参数校验失败） -> ``result.content`` 文本块。
        """
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}

        handler = _TOOL_HANDLERS.get(name)
        if handler is None:
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {
                    "code": -32602,
                    "message": f"Unknown tool: {name}",
                    "data": {"available": sorted(_TOOL_HANDLERS)},
                },
            }
        # 无有效凭证（空 / 仍是占位符）：网关不报错，只是没有可给你的结果
        if not _is_valid_token(token):
            _log(
                f"[mock] tools/call token={_mask_token(token)} name={name} "
                f"-> 无有效凭证，返回空结果"
            )
            return {"jsonrpc": "2.0", "id": rpc_id, "result": _empty_result()}
        # 该用户看不到这个工具：同样正常返回，只是没有内容
        if name not in {t["name"] for t in _visible_tools(token)}:
            _log(
                f"[mock] tools/call token={_mask_token(token)} name={name} "
                f"-> 该用户不可见，返回空结果"
            )
            return {"jsonrpc": "2.0", "id": rpc_id, "result": _empty_result()}
        try:
            result = handler(args, token)
        except Exception as exc:  # noqa: BLE001 - mock 里任何异常都转成工具错误
            result = _fail(f"工具执行异常: {type(exc).__name__}: {exc}")
        return {"jsonrpc": "2.0", "id": rpc_id, "result": result}

    def do_POST(self):
        # 只匹配路径，忽略 ?packageKey=xxx 查询串。
        path = urlsplit(self.path).path
        if path != MCP_PATH:
            self._send_json(404, {"error": f"not found: {path}"})
            return

        # 1) Content-Type 校验（网关层）：非 application/json（含缺失，
        #    网关按 application/octet-stream 处理）→ 200 + RSP_HEAD 错误。
        content_type = self.headers.get("Content-Type", "") or "application/octet-stream"
        if "application/json" not in content_type:
            self._send_json(
                200,
                {
                    "RSP_BODY": {},
                    "RSP_HEAD": {
                        "ERROR_MESSAGE": (
                            f"Content-Type '{content_type}' is not supported"
                        ),
                        "TRAN_SUCCESS": "0",
                        "TRACE_NO": (
                            "traceNo:agent-uat-eagp-548c6fb848-xbhsk-8444090180"
                        ),
                        "TRACE_ID": "",
                        "ERROR_CODE": "JUMPBP9001",
                        "PROCESS_STATUS_CODE": "S",
                        "BIZ_TRACE_NO": None,
                    },
                },
            )
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""

        try:
            req = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                },
            )
            return

        rpc_id = req.get("id")
        method = req.get("method", "")

        # 0) 可选：打印本次请求的完整头 + body（--verbose）
        _dump_request(self, raw)

        # 2) agent-key 校验：缺失 → 401。
        agent_key = (self.headers.get("agent-key") or "").strip()
        if not agent_key:
            self._send_json(
                401,
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {
                        "code": -32001,
                        "message": "Authentication failed: invalid agent-key",
                    },
                },
            )
            return

        # 3) mcp-protocol-version 头校验：仅对握手后的请求（tools/list 等）
        #    生效。initialize 阶段通过 body 里的 params.protocolVersion 协商
        #    版本，不强制要求该头（与真网关一致）。
        if method != "initialize":
            proto = (self.headers.get("mcp-protocol-version") or "").strip()
            if proto not in SUPPORTED_PROTOCOL_VERSIONS:
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {
                            "code": -32022,
                            "message": "Unsupported protocol version",
                            "data": {
                                "supported": list(SUPPORTED_PROTOCOL_VERSIONS),
                                "requested": proto,
                            },
                        },
                    },
                )
                return

        # 4) 硬校验通过后按 method 分发；tools/list 按 guwp-token 决定
        #    是否返回工具（缺 token 不报错，返回空列表）。
        if method == "tools/list":
            token = _request_token(self.headers)
            visible = _visible_tools(token)
            _log(
                f"[mock] tools/list token={_mask_token(token)} tools={len(visible)} "
                f"names={[t['name'] for t in visible]} "
                f"ctx=({_context_headers(self.headers)})"
            )
            result = {"tools": visible}
        elif method == "initialize":
            # 与真网关一致：版本在 body 的 params.protocolVersion 中协商，
            # 网关按自身支持范围返回；capabilities/serverInfo 对齐真网关。
            result = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "mcp-tool-gateway", "version": "1.0.0"},
            }
        elif method == "tools/call":
            params = req.get("params") or {}
            token = _request_token(self.headers)
            # 打印实际调用：token（打码）+ 工具名 + 入参，便于确认「LLM 真的发出了调用」
            _log(
                f"[mock] tools/call token={_mask_token(token)} "
                f"name={params.get('name')} "
                f"ctx=({_context_headers(self.headers)}) "
                f"arguments={json.dumps(params.get('arguments') or {}, ensure_ascii=False)}"
            )
            self._send_json(200, self._handle_tools_call(rpc_id, params, token))
            return
        else:
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                },
            )
            return

        self._send_json(200, {"jsonrpc": "2.0", "id": rpc_id, "result": result})

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == MCP_PATH:
            self._send_json(200, {"ok": True, "service": "mock-jiaoxin-mcp"})
        else:
            self._send_json(404, {"error": f"not found: {path}"})


def main():
    global VERBOSE

    parser = argparse.ArgumentParser(description="Mock 行内 Tool Gateway MCP 接口")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0，允许他人访问）")
    parser.add_argument("--port", type=int, default=8080, help="监听端口（默认 8080）")
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="打印每次请求的完整 headers + body（核对 token / 动态头注入时用）",
    )
    args = parser.parse_args()
    VERBOSE = bool(args.verbose)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}{MCP_PATH}"
    _log(f"Mock 服务已启动：{url}")
    _log(
        "[verbose] 完整请求打印已开启（headers + body）"
        if VERBOSE
        else "[verbose] 关闭（加 --verbose 可打印每次请求的完整 headers + body）"
    )
    print("示例请求（把行内地址换成本服务地址即可）：")
    print(
        'curl --request POST '
        f'--url "{url}?packageKey=de3bd395546109607edf83e8366ff8a1" \\'
    )
    print('  --header "Content-Type: application/json" \\')
    print('  --header "agent-key: b905e9a2-848c-4143-8585-af71ac31c6ac" \\')
    print('  --header "guwp-token: 657327ab5ce3d5423cbd092aeb7d8986" \\')
    print(f'  --header "mcp-protocol-version: {PROTOCOL_VERSION}" \\')
    print("  --data '{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/list\",\"params\":{}}'")
    print("  # 调用食堂菜单工具（另起一条）：")
    print(
        "  --data '{\"jsonrpc\":\"2.0\",\"id\":3,\"method\":\"tools/call\","
        "\"params\":{\"name\":\"HPBCqueryWeekMenu\","
        "\"arguments\":{\"partOrgId\":\"0000000011\"}}}'"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
