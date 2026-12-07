"""Freeze reproducible synthetic memory tasks grounded in the public baseline source."""

import ast
import hashlib
import json
from uuid import NAMESPACE_URL, uuid5

BASE = "6a6b19664596a1ed212ea2d51f8205dabfe5a442"

# Two independently worded requests per module. Their answer key is the cited AST
# definition and source line, before retrieval, embeddings, or parameter selection.
CASES = [
    (
        "agents/numeric",
        "revenue_metrics",
        "同一订单出现多次支付事件时怎样核算收入",
        "Which metric picks the earliest paid event even at zero?",
    ),
    (
        "agents/tools",
        "bind_harness_mcp",
        "MCP 读取源授权在哪里固定到调查上下文中",
        "Where are source grants pinned in the R4 context ledger?",
    ),
    (
        "benchmark/reconcile",
        "reconcile_rejected",
        "何时才能在核账后释放明确被拒的调用",
        "Match provider bills to all known usage before releasing a rejection",
    ),
    (
        "benchmark/run",
        "same_model_protocol",
        "模型配置对照如何排除客户端初始化差异",
        "Which comparison allows only client setup and I/O accounting differences?",
    ),
    (
        "commerce/results",
        "record_candidate",
        "失败的尝试也要保存独立结果，在哪个环节",
        "Attach an independent outcome to unsuccessful as well as successful attempts",
    ),
    (
        "commerce/review",
        "certificate",
        "后续失败会怎样影响先前通过的 SQL 证明",
        "Where does a later failure supersede an earlier passing attestation?",
    ),
    (
        "context/builder",
        "ContextSectionUsage",
        "如何记录每个上下文片段的 token 用量",
        "Track token accounting for one fixed context section",
    ),
    (
        "context/compactor",
        "authority_claims",
        "怎样标出不可信观察中自称有权限的语句",
        "Extract sentences asserting authority from untrusted observations",
    ),
    (
        "context/policy",
        "message_input_bound",
        "如何保守计算消息的 UTF-8 输入上界",
        "Which bound is shared with the analysis adapter and ledger?",
    ),
    (
        "coordination/engine",
        "Engine",
        "谁持有全局协调锁并负责业务事务",
        "One PostgreSQL session owns both coordination and the global transactions",
    ),
    (
        "effects/dispatcher",
        "DefinitiveFailure",
        "外部系统明确没有创建对象时记为什么结果",
        "A definitive rejection where the remote object was never created",
    ),
    (
        "findings/discovery",
        "classify_finding",
        "怎样把可以确认的缺陷与一般改进建议区分开",
        "Separate repository risk and quality advice from actual defects",
    ),
    (
        "findings/model",
        "normalize_path",
        "规范化仓库内路径时哪里保留大小写",
        "Preserve the original case of repository-relative paths",
    ),
    (
        "findings/store",
        "FindingStore",
        "如何防止同一个观测被统计成多个缺陷",
        "Deduplicate findings observed within one run",
    ),
    (
        "general_agent/actions",
        "issue_lease",
        "哪个服务能签发仅对当前任务有效的操作租约",
        "Trusted owner issues a lease tied to the task grant",
    ),
    (
        "general_agent/capabilities",
        "check_schema",
        "如何检查限定大小且不加载外部引用的 JSON Schema",
        "Validate a self-contained bounded schema without resolving remote references",
    ),
    (
        "general_agent/coding_executor",
        "CodingOptions",
        "如何把测试执行配置留在服务端",
        "Where do server-selected fixture options stay outside public task requests?",
    ),
    (
        "general_agent/contracts",
        "OutcomeVerificationReceipt",
        "验证完成标准后由谁发布 CAS 收据",
        "Locate a trusted receipt for evaluating a single completion criterion",
    ),
    (
        "general_agent/data_analysis",
        "execute",
        "分析固定 CAS 请求时允许哪些输入",
        "Analyze CAS-pinned data without shell, file or URL arguments",
    ),
    (
        "general_agent/data_worker",
        "_group_order",
        "内存表可以接受哪些预设的分组查询",
        "Only a bound built-in grouping query may inspect this table",
    ),
    (
        "general_agent/executors",
        "run",
        "谁有权决定 handler 和执行授权",
        "Server-owned dispatch selects the handler and grants",
    ),
    (
        "general_agent/graph",
        "model_plan",
        "规划器能否取得工具或绕过模型预算",
        "Budgeted structured planner port without exposed tools",
    ),
    (
        "general_agent/graph_store",
        "plan_with_model",
        "如何接收已经授权并计量的模型规划接口",
        "Accept a preauthorized metered port for planning",
    ),
    (
        "general_agent/office",
        "OfficeGrant",
        "如何表示文档操作的精确对象范围",
        "Scope an office operation and target using the trusted account adapter",
    ),
    (
        "general_agent/office_google",
        "GoogleOfficeConnector",
        "Google 办公变更通过哪一个分发器提交",
        "OAuth Bearer mutations are routed through GA04 dispatch",
    ),
    (
        "general_agent/research",
        "ResearchExecutor",
        "研究节点怎样使用可信来源目录并检查引用",
        "Look up the research source catalog and mechanical citations",
    ),
    (
        "general_agent/research_pdf",
        "UnsupportedPDFGlyph",
        "PDF 字体无法原样显示某个字符时如何报告",
        "Report a codepoint the embedded fonts cannot render",
    ),
    (
        "general_agent/research_web",
        "normalized_uri",
        "HTTPS 来源怎样规范化并检查域名与解析地址",
        "Canonical public HTTPS location with origin checks at the connector",
    ),
    (
        "general_agent/verification_store",
        "install",
        "独立的验证契约是怎样安装到服务中的",
        "Install the independently authored verification contract",
    ),
    (
        "graph/read_jobs",
        "ReadJobs",
        "持久只读作业如何避免堵塞控制循环",
        "Wait for read-only work without blocking the graph control loop",
    ),
    (
        "harness/acceptance",
        "AcceptanceBinding",
        "完整性回执能够证明哪些验收内容",
        "Distinguish an integrity receipt from passing every natural language clause",
    ),
    (
        "harness/adapters",
        "LocalWorkspace",
        "哪个工作区有修改前镜像检查和树快照",
        "Use a filesystem workspace with pre-image and tree hash checks",
    ),
    (
        "harness/broker",
        "CapabilityLease",
        "如何表示对一个任务工作区的限定能力授权",
        "A capability grant explicitly limited to a task workspace",
    ),
    (
        "harness/client",
        "HarnessAPIError",
        "服务拒绝请求或返回无效协议响应时如何报告",
        "Server rejected the request or returned an invalid protocol response",
    ),
    (
        "harness/coding_loop",
        "TaskPolicy",
        "不同任务类型的重试与验收策略在哪里决定",
        "Per-kind policy for attempts and acceptance",
    ),
    (
        "harness/commands",
        "ReadinessProbe",
        "容器网络命名空间内的固定就绪探针由谁运行",
        "Broker-executed readiness probe in the container network namespace",
    ),
    (
        "harness/context_tools",
        "archive",
        "可信观察和带来源的命令记录由哪里归档",
        "Import trusted observations and provenanced command captures",
    ),
    (
        "harness/contracts",
        "normalize_relative_path",
        "哪个校验器拒绝越界的相对路径",
        "Repository relative path normalization with traversal rejection",
    ),
    (
        "harness/delegation",
        "RepositoryExpert",
        "仓库专家复用接口时调用费用和源授权由谁管理",
        "Use shared experts with Harness-owned source and cost authorities",
    ),
    (
        "harness/diagnostics",
        "failure_diagnosis",
        "如何把失败证据和确定性与旧原因分开返回",
        "Report evidence and certainty separately from the old outcome reason",
    ),
    (
        "harness/events",
        "_public",
        "哪些代码在事件离开进程前过滤内部字段",
        "Strip internal reasoning fields before publishing process observations",
    ),
    (
        "harness/extension_adapters",
        "WorkspaceProbeExtension",
        "离线沙箱中单文件读取许可有什么示例",
        "Example adapter for one authorized file in an offline sandbox",
    ),
    (
        "harness/extensions",
        "ExtensionAccess",
        "扩展的可信授权视图应从哪里生成",
        "Trusted grant projection cannot be reconstructed from project text",
    ),
    (
        "harness/github_delivery",
        "_validate",
        "远程交付的每一步怎样重新验证当前权限",
        "SQL-only authority and fence check for each delivery step",
    ),
    (
        "harness/github_ledger",
        "HarnessGitHubLedger",
        "哪个发布日志配合租约分发器使用",
        "Publication journal for the leased publication dispatcher",
    ),
    (
        "harness/github_remote",
        "GitHubRESTReader",
        "固定来源读取遇到分页截断时怎么处理",
        "Do not report truncated pagination as a successful REST read",
    ),
    (
        "harness/inbox",
        "wait_for_answer",
        "向用户提问后哪些情况可结束等待",
        "Wait for an answer, a task cancellation or a timeout",
    ),
    (
        "harness/incremental",
        "apply_replacements",
        "增量替换时怎样校验哈希并限制最终大小",
        "Apply hash-pinned replacements and reject oversized results",
    ),
    (
        "harness/ledger",
        "resource_snapshot",
        "如何读取当前资源授权而不修改预留金额",
        "Observe task and shared authority without resetting or reserving resources",
    ),
    (
        "harness/legacy",
        "LegacyAnalysisAdapter",
        "公开历史分析 Run 的只读接口在哪里",
        "Expose an existing analysis run without granting writes",
    ),
    (
        "harness/lifecycle_validation",
        "validate_lifecycle_result",
        "若 R04 观察的范围错误评分应怎样处理",
        "Missing or wrong-scope R04 observations cannot qualify for a pass",
    ),
    (
        "harness/long_context",
        "WorkingState",
        "长上下文状态投影的权威来自哪里",
        "Projection of current authorities without creating new authorization",
    ),
    (
        "harness/model",
        "estimate_tokens",
        "发出请求前怎样保守估算 token 数",
        "Conservative token estimate prior to a provider request",
    ),
    (
        "harness/offline_fixture",
        "addrconfig_interface",
        "离线验收如何声明可用 IPv4 而没有默认路由",
        "Advertise IPv4 with no peer or external default route",
    ),
    (
        "harness/offline_network",
        "remove_network",
        "清理离线网络时如何匹配命名空间的拥有者",
        "Remove only the namespace owner with matching labels",
    ),
    (
        "harness/output_protocol",
        "validate_output_result",
        "验收协议如何处理未绑定或被截断的最终回复",
        "Frozen profiles reject a truncated or unbound final reply",
    ),
    (
        "harness/persistence",
        "_checkpoint_bytes",
        "检查点怎样把来源与历史放在检索视图外",
        "Store history and receipts outside the selected index in CAS",
    ),
    (
        "harness/plugins",
        "PluginCatalog",
        "可信插件目录怎样绑定操作员更新的锁文件",
        "Bind a package catalog to the operator's atomic lock update",
    ),
    (
        "harness/product",
        "infer_intent",
        "初始意图策略和后续步骤规划如何分工",
        "The initial policy choice precedes planning of individual steps",
    ),
    (
        "harness/product_models",
        "product_model_reservation",
        "如何将模型请求报价绑定预留结算账本",
        "Quote a request against the existing reserve and settle ledger",
    ),
]


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def freeze(source, count):
    docs, questions = [], []
    symbols = []
    for f in sorted((source / "src/mgar_v3").rglob("*.py")):
        rel = str(f.relative_to(source / "src/mgar_v3"))[:-3]
        for node in ast.walk(ast.parse(f.read_text())):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(node):
                line = ast.get_docstring(node).splitlines()[0]
                if line and len(line) <= 300:
                    symbols.append((rel, node.name, line, node.lineno))
    ordered = sorted(CASES, key=lambda x: checksum(x[0].encode()))
    symbols.sort(key=lambda x: checksum(repr(x).encode()))
    used = set()

    def add(module, name, line, number, i, target=None):
        ident = str(uuid5(NAMESPACE_URL, f"mi2-v1:{module}:{name}:{number}:{i}"))
        scoped = target is not None and target % 5 == 0
        tag = f"{module}:{name}:{number}"
        summary = f"{tag}\n{line}"
        if target is not None and target % 12 == 0:
            summary = (
                "The following observation was collected from the frozen repository. " * 10
                + "\n"
                + summary
            )
        docs.append(
            {
                "id": ident,
                "subject": tag,
                "object": line,
                "body": summary,
                "serial": i,
                "scope": "commit" if scoped else "repository",
                "source_line": number,
                "module": module,
                "actor": "mi2eval",
                "commit": BASE if scoped else None,
            }
        )
        return ident

    for i, (module, name, zh, en) in enumerate(ordered):
        sym = next(e for e in symbols if e[:2] == (module, name))
        used.add(sym[:2])
        ids = [add(*sym, len(docs), i)]
        if i % 10 == 0:
            ids.append(add(*sym, len(docs), i))
        scope = {"scope": "commit", "commit": BASE} if i % 5 == 0 else {}
        for lang, wording in [("zh", zh), ("en", en)]:
            if lang == "en" and i % 4 == 1:
                wording += f" ({name})"
            if i % 12 == 0:
                # This exact marker lives only in the tail of the immutable CAS body.
                marker = f"CHECK_{checksum(module.encode())[:8].upper()}"
                for d in docs:
                    if d["id"] in ids:
                        d["body"] += f"\n{marker}" if marker not in d["body"] else ""
                wording += f" {marker}"
            questions.append(
                {
                    "id": f"{i:02d}-{lang}",
                    "family": module,
                    "language": lang,
                    "split": "dev" if i < 30 else "holdout",
                    "query": wording,
                    "relevant": ids,
                    "scope": scope,
                    "source": [module, sym[3], name],
                }
            )
    for sym in symbols:
        if sym[:2] in used:
            continue
        add(*sym, len(docs))
        used.add(sym[:2])
        if len(docs) >= min(count, 256):
            break
    while len(docs) < count:
        i = len(docs)
        module, name, line, num = symbols[i % len(symbols)]
        add(module, name, line, num, i)
        docs[-1]["body"] = f"Observed revision {i}: {name}."
        docs[-1]["subject"] = f"scale/{i}/{name}"
        docs[-1]["object"] = f"Revision {i}"
    # Spread judged families across chronology, including the oldest. Every split is
    # frozen before retrieval. Distractors and later revisions are not family rewrites.
    docs.sort(key=lambda d: checksum(d["id"].encode()))
    oldest_id = questions[0]["relevant"][0]
    docs.sort(key=lambda d: d["id"] != oldest_id)
    for i, d in enumerate(docs):
        d["serial"] = i
    return docs, questions


def dump(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, default=str) + "\n"
    )
