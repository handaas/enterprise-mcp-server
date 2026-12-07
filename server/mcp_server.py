# 全局导入
import json
import os
from hashlib import md5
import requests
from mcp.server.fastmcp import FastMCP
from dotenv import load_dotenv
import sys
import threading
import time
from requests.adapters import HTTPAdapter

load_dotenv()

description = """
该MCP服务, 提供企业信息洞察, 包括企业工商信息、企业简介、企业标签、企业主营方向、企业控股股东信息、企业对外投资信息、企业分支机构信息、企业主要人员信息等。在调用需要企业全称的接口时，需要先调用关键词模糊查询企业接口进行补全后，再调用该接口。
"""

mcp = FastMCP("企业信息洞察", instructions=description, dependencies=["python-dotenv", "requests"])

INTEGRATOR_ID = os.environ.get("INTEGRATOR_ID")
SECRET_ID = os.environ.get("SECRET_ID")
SECRET_KEY = os.environ.get("SECRET_KEY")


DEFAULT_PRODUCT_QPS = 5.0


def _resolve_product_qps(default: float = DEFAULT_PRODUCT_QPS) -> float:
    raw = os.environ.get("HANDAAS_PRODUCT_QPS")
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except ValueError:
        return default
    if val != val or val == float("inf") or val == float("-inf"):
        return default
    return val


_RATE_LIMIT_SLEEP = time.sleep


class _ProductRateLimiter:
    """相同 product_id 的单机频率限制器（默认 5 QPS，不同商品互不阻塞）。"""

    def __init__(self, qps=None, sleep_fn=None):
        self._fixed_qps = qps
        self._sleep = sleep_fn or _RATE_LIMIT_SLEEP
        self._lock = threading.Lock()
        self._next_allowed = {}

    def _qps(self) -> float:
        return _resolve_product_qps() if self._fixed_qps is None else self._fixed_qps

    def acquire(self, product_id: str) -> float:
        qps = self._qps()
        if qps <= 0 or not product_id:
            return 0.0
        interval = 1.0 / qps
        with self._lock:
            now = time.monotonic()
            if len(self._next_allowed) > 1024:
                self._next_allowed = {k: v for k, v in self._next_allowed.items() if v > now}
            scheduled = self._next_allowed.get(product_id, now)
            if scheduled < now:
                scheduled = now
            self._next_allowed[product_id] = scheduled + interval
            wait = scheduled - now
        if wait > 0:
            self._sleep(wait)
        return wait

    def reset(self, product_id=None) -> None:
        with self._lock:
            if product_id is None:
                self._next_allowed.clear()
            else:
                self._next_allowed.pop(product_id, None)


_PRODUCT_RATE_LIMITER = _ProductRateLimiter()


_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION = None


def _get_http_session():
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        with _HTTP_SESSION_LOCK:
            if _HTTP_SESSION is None:
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
                sess.mount("https://", adapter)
                sess.mount("http://", adapter)
                _HTTP_SESSION = sess
    return _HTTP_SESSION


def _is_unpatched_requests_post() -> bool:
    fn = getattr(requests, "post", None)
    return (
        callable(fn)
        and getattr(fn, "__module__", "") == "requests.api"
        and getattr(fn, "__name__", "") == "post"
    )


def _post_gateway(url, **kwargs):
    if not _is_unpatched_requests_post():
        return requests.post(url, **kwargs)
    return _get_http_session().post(url, **kwargs)


def call_api(product_id: str, params: dict) -> dict:
    """
    调用API接口

    参数:
      - product_id: 数据产品ID
      - params: 接口参数
      - integrator_id: 对接器ID(可选)
    """
    if not params:
        params = {}

    if not INTEGRATOR_ID:
        return {"error": "对接器ID不能为空"}

    call_params = {
        'product_id': product_id,
        'secret_id': SECRET_ID,
        'params': json.dumps(params, ensure_ascii=False)
    }

    # 签名生成
    keys = sorted(list(call_params.keys()))
    params_str = ''
    for key in keys:
        params_str += str(call_params[key])
    params_str += SECRET_KEY
    sign = md5(params_str.encode('utf-8')).hexdigest()

    call_params["signature"] = sign

    # 调用API
    url = f'https://console.handaas.com/api/v1/integrator/call_api/{INTEGRATOR_ID}'
    try:
        _PRODUCT_RATE_LIMITER.acquire(product_id)
        response = _post_gateway(url, data=call_params, timeout=30)
        if response.status_code == 200:
            try:
                response_json = response.json()
            except ValueError:
                return "查询失败：上游返回非 JSON 响应"
            if not isinstance(response_json, dict):
                return "查询失败：上游返回非对象响应"
            return response_json.get("data", None) or response_json.get("msgCN", None) or response_json
        else:
            return f"接口调用失败，状态码：{response.status_code}"
    except requests.Timeout:
        return "查询失败：上游请求超时"
    except Exception:
        return "查询失败"

@mcp.tool()
def enterprise_get_keyword_search(matchKeyword: str, pageIndex: int = None, pageSize: int = 50) -> dict:
    """
    关键词模糊查询企业
    该接口的功能是根据提供的企业名称、人名、品牌、产品、岗位等关键词模糊查询相关企业列表。返回匹配的企业列表及其详细信息，用于查找和识别特定的企业信息。

    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 查询各类信息包含匹配关键词的企业
    - pageIndex: 分页开始位置 类型：int - 默认从1开始
    - pageSize: 分页结束位置 类型：int - 一页最多获取50条数据, 不能超过50, 超过50的统一用50代替

    返回参数:
    - total: 总数 类型：int
    - resultList:查询返回企业信息列表 类型：list of dict:
        - annualTurnover: 年营业额 类型：string
        - formerNames: 曾用名 类型：list of string
        - address: 注册地址 类型：string
        - foundTime: 成立时间 类型：string
        - enterpriseType: 企业主体类型 类型：string
        - legalRepresentative: 法定代表人 类型：string
        - legalRepresentativeId: 法定代表人id 类型：string
        - homepage: 企业官网 类型：string
        - prmtKeys: 推广关键词 类型：list of string
        - operStatus: 企业状态 类型：string
        - logo: 企业logo 类型：string
        - nameId: 企业id 类型：string
        - regCapitalCoinType: 注册资本币种 类型：string
        - regCapitalValue: 注册资本金额 类型：int
        - name: 企业名称 类型：string
        - catchReason: 命中原因 类型：dict
            - catchReason.name: 企业名称 类型：list of string
            - catchReason.formerNames: 曾用名 类型：list of string
            - catchReason.holderList: 股东 类型：list of string
            - catchReason.recruitingName: 招聘岗位 类型：list of string
            - catchReason.address: 地址 类型：list of string
            - catchReason.operBrandList: 品牌 类型：list of string
            - catchReason.goodsNameList: 产品名称 类型：list of string
            - catchReason.phoneList: 固话 类型：list of string
            - catchReason.emailList: 邮箱 类型：list of string
            - catchReason.mobileList: 手机 类型：list of string
            - catchReason.patentNameList: 专利 类型：list of string
            - catchReason.certNameList: 资质证书 类型：list of string
            - catchReason.prmtKeys: 推广关键词 类型：list of string
            - catchReason.socialCreditCode: 统一社会信用代码 类型：list of string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'pageIndex': pageIndex,
        'pageSize': pageSize,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('675cea1f0e009a9ea37edaa1', params)


@mcp.tool()
def enterprise_get_enterprise_base_info(keyword: str) -> dict:
    """
    该接口通过输入企业全称查询企业工商信息、企业简介和企业标签，可根据真实返回识别公司是做什么的及其主营方向。如果没有全称则需要先调用关键词模糊查询企业接口进行补全后，再调用该接口。

    参数:
      - keyword: 企业全称 类型：string
    返回值:
      - base_info: 企业工商信息 类型：list of dict:
      - desc: 企业简介 类型：string
      - tag: 企业标签 类型：list of dict:
    """
    try:
        # 调用模糊搜索接口
        enterprise_base_info = call_api("66dbccbec7a7e3460f5e613f", {"matchKeyword": keyword})
        enterprise_desc = call_api("6682b0b370f56cb7d77701e0", {"matchKeyword": keyword})
        enterprise_tag = call_api("669e531ce1fd7bff82321d8d", {"matchKeyword": keyword})

        return {
            "base_info": enterprise_base_info,
            "desc": enterprise_desc,
            "tag": enterprise_tag
        }
    except Exception as e:
        return "查询失败"


@mcp.tool()
def enterprise_get_enterprise_holder_info(keyword: str) -> dict:
    """
    该接口通过输入企业全称查询企业控股股东信息。如果没有全称则需要先调用关键词模糊查询企业接口进行补全后，再调用该接口。该信息通过工商信息及旷湖全部数据分析得出。

    参数:
      - keyword: 企业全称 类型：string
    返回值:
      - holderList: 股东列表（工商公示） 类型：list of dict:
        - holderType: 股东类型 类型：string
        - name: 股东名称 类型：string
        - humanId: 人员id 类型：string
        - payAmount: 实缴金额 类型：list of dict:
        - ratio: 持股比例 类型：float
        - subscriptionDetail: 认缴信息 类型：list of dict:
      - stockHolderList：股东列表（最新公示）来自于上市信息 类型：list of dict:
        - entityType: 主体类型 类型：string
        - nameId: 企业id 类型：string
        - name: 企业名称 类型：string
        - shareHolding: 持有金额 类型：int
        - shareHoldingRatio: 持股比例 类型：float
        - shareHoldingType: 持股类型 类型：string
    """
    try:
        # 调用模糊搜索接口
        holder_info = call_api("66b485eadaf8c77fb249a441", {"matchKeyword": keyword})
        return holder_info
    except Exception as e:
        return "查询失败"


@mcp.tool()
def enterprise_get_enterprise_invest_info(keyword: str) -> dict:
    """
    该接口通过输入企业全称查询企业的对外投资信息。如果没有全称则需要先调用关键词模糊查询企业接口进行补全后，再调用该接口。该信息通过工商信息及旷湖全部数据分析得出。

    参数:
      - keyword: 企业全称 类型：string

    返回值:
      - resultList: 对外投资结果列表 类型：list of dict:
        - addressValue: 被投资公司所属地区 类型：list of dict:
        - business: 被投资公司经营范围 类型：string
        - foundTime: 被投资公司成立日期 类型：string
        - isListed: 被投资公司上市状态 类型：int
        - legalRepresentative: 被投资公司法定代表人 类型：string
        - name: 对外投资企业名 类型：string
        - operStatus: 对外投资企业经营状态 类型：string
        - ratio: 占股比例 类型：float
        - regCapital: 被投资公司注册资本 类型：list of dict:
        - scCode: 对外投资企业统一信用编码 类型：string
        - subscriptionAmount: 投资金额信息 类型：list of dict:
    """
    try:
        # 调用模糊搜索接口
        invest_info = call_api("669e5ee54efb02e6f96c7c9c", {"matchKeyword": keyword})
        return invest_info
    except Exception as e:
        return "查询失败"


@mcp.tool()
def enterprise_get_enterprise_branch_info(keyword: str) -> dict:
    """
    该接口通过输入企业全称查询企业的分支机构信息，分支机构信息来源于工商公示。如果没有全称则需要先调用关键词模糊查询企业接口进行补全后，再调用该接口。

    参数:
      - keyword: 企业全称 类型：string

    返回值:
      - resultList: 对外投资结果列表  类型：list of dict:
        - addressValue: 地址信息 类型：list of dict:
        - foundTime: 成立时间 类型：string
        - legalRepresentative: 法定代表人 类型：string
        - name: 机构名称 类型：string
        - operStatus: 经营状态 类型：list of dict:
        - orgCode: 组织机构代码 类型：string
        - registrationAuthority: 登记机关 类型：string
        - socialCreditCode: 统一社会信用代码 类型：string
      - total: 总数 类型：int
    """
    try:
        # 调用模糊搜索接口
        branch_info = call_api("669fa757c629692bdb8d80b7", {"matchKeyword": keyword})
        return branch_info
    except Exception as e:
        return "查询失败"


@mcp.tool()
def enterprise_get_enterprise_main_person_info(keyword: str) -> dict:
    """
    该接口通过输入企业全称查询企业的主要人员信息，主要人员信息来源于工商公示。如果没有全称则需要先调用关键词模糊查询企业接口进行补全后，再调用该接口。

    参数:
      - keyword: 企业全称 类型：string

    返回值:
      - resultList: 对外投资结果列表 类型：list of dict:
        - name: 成员名称 类型：string
        - position: 职位 类型：list of dict:
        - ratio: 持股比例 类型：float
        - relatedEnterpriseCurrentNum: 现任职企业数 类型：int
        - relatedEnterpriseHistoryNum: 曾任职企业数 类型：int
      - total: 总数 类型：int
    """
    try:
        # 调用模糊搜索接口
        main_person_info = call_api("669fa60021b2cee211ad3ef2", {"matchKeyword": keyword})
        return main_person_info
    except Exception as e:
        return "查询失败"


@mcp.tool()
def enterprise_get_actual_controller(matchKeyword: str, keywordType: str = "name") -> dict:
    """
    查询企业实际控制人及其多层控股控制链路。

    参数:
      - matchKeyword: 企业名称、企业ID、注册号或统一社会信用代码 类型：string
      - keywordType: 主体类型枚举（name/nameId/regNumber/socialCreditCode），默认 name
    返回值:
      - entityId: 实际控制人主体ID
      - name: 实际控制人名称
      - entityType: 实际控制人类型
      - percent: 直接持股或表决比例
      - percentTotal: 累计控制比例
      - pathCount: 控制链路数量
      - paths: 多级控制路径明细
    """
    params = {"matchKeyword": matchKeyword, "keywordType": keywordType or "name"}
    return call_api("669fa54f750987876317b308", params)


@mcp.tool()
def enterprise_get_four_level_graph(matchKeyword: str, keywordType: str = "name") -> dict:
    """
    一次性查询企业四级股权与对外投资穿透图谱。

    参数:
      - matchKeyword: 企业名称、企业ID、注册号或统一社会信用代码 类型：string
      - keywordType: 主体类型枚举（name/nameId/regNumber/socialCreditCode），默认 name
    返回值:
      - calHolderList: 工商公示股东多级穿透树
      - calStockHolderList: 最新公示股东多级穿透树
      - calInvestList: 对外投资多级穿透树
      - isHolderOverLength: 股东列表是否超长截断
      - isInvestOverLength: 对外投资是否超长截断
    """
    params = {"matchKeyword": matchKeyword, "keywordType": keywordType or "name"}
    return call_api("66b0a51fce5e524754b85009", params)




# =============================================================================
# 领域深度分析内化增强工具（原实验期跨源验证高价值工具合并入本服务，实现单 MCP 闭环）
# =============================================================================

@mcp.tool()
def enterprise_get_bidding_info(matchKeyword: str, pageSize: int = 10, keywordType: str = None, pageIndex: int = 1) -> dict:
    """
    该接口的功能是根据输入的企业标识符（企业名称、注册号、统一社会信用代码或企业id）和主体类型，查询并返回该企业参与的招投标信息，包括招投标公告类型、项目地区、公告详情及与之相关的企业信息。此接口的用途主要是在招投标信息管理系统中，帮助用户获取特定企业的招投标参与记录和项目详情，可用于企业信用审查、合作伙伴评估、市场竞争分析等场景。如果没有企业全称则先调取fuzzy_search接口获取企业全称。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id
    - pageSize: 分页大小 类型：int - 一页最多获取50条数据
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）
    - pageIndex: 页码 类型：int - 默认从1开始

    返回参数:
    - total: 总数 类型：int
    - resultList: 结果列表 类型：list of dict
        - biddingId: 招投标Id 类型：string
        - infoType: 招投标公告类型 类型：string
        - projectAmount: 项目金额 类型：string
        - projectRegion: 项目地区 类型：dict
        - publishDate: 公告发布时间 类型：int
        - role: 招投标角色 类型：string - 招标，中标
        - title: 公告标题 类型：string
        - winningBidderList: 中标企业 类型：list of dict
            - name: 企业名称 类型：string
            - nameId: 企业ID 类型：string
        - subjectMatterList: 标的物 类型：list of string
        - purchasingBidderList: 招标企业 类型：list of dict
            - name: 企业名称 类型：string
            - nameId: 企业ID 类型：string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'pageSize': pageSize,
        'keywordType': keywordType,
        'pageIndex': pageIndex,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66bf124bf134a4c21b4fc2fa', params)


@mcp.tool()
def enterprise_get_litigation_risk_profile(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是查询企业的法律诉讼风险情况，输出包括法院公告、立案公告、开庭公告、裁判文书、被执行人、失信被执行人和限制高消费等信息，帮助用户评估企业的法律风险状况。该接口可能用于信贷风险评估、投资决策支持、企业合规审核、大数据分析中的舆情监测等场景，在这些场合中，获取企业的法律风险信息可以支持更全面的风险评估和决策过程。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66bb1aa834d3cd3e43928163', params)

if __name__ == "__main__":
    print("正在启动MCP服务...")
    # 解析第一个参数
    if len(sys.argv) > 1:
        start_type = sys.argv[1]
    else:
        start_type = "stdio"

    print(f"启动方式: {start_type}")
    if start_type == "stdio":
        print("正在使用stdio方式启动MCP服务器...")
        mcp.run(transport="stdio")
    if start_type == "sse":
        print("正在使用sse方式启动MCP服务器...")
        mcp.run(transport="sse")
    elif start_type == "streamable-http":
        print("正在使用streamable-http方式启动MCP服务器...")
        mcp.run(transport="streamable-http")
    else:
        print("请输入正确的启动方式: stdio 或 sse 或 streamable-http")
        exit(1)
