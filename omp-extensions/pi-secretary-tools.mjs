// pi 飞书秘书受控原生工具扩展：仅暴露秘书白名单原子工具，通过本机单次 Unix Socket 桥接回 Python 处理器。
import http from "node:http";

const TOOL_SPECS = [
  {
    name: "get_task_detail",
    label: "查询任务详情",
    description: "按需现查指定 GitLab 任务的实时进度、标签、STATE.md、待用户事项及最近评论（只读）。",
    parameters: {
      type: "object",
      properties: {
        iid: { type: "integer", description: "GitLab issue 编号" },
        project: { type: "string", description: "可选，GitLab 项目路径（如 frontend/web-mono）" },
      },
      required: ["iid"],
    },
  },
  {
    name: "get_overview",
    label: "查询任务总览",
    description: "查询全部在途任务的实时总览、待处理清单、已暂停任务与静音状态（只读）。",
    parameters: {
      type: "object",
      properties: {
        include_paused: { type: "boolean", description: "可选，是否包含已暂停巡检的任务，默认 false" },
      },
    },
  },
  {
    name: "set_patrol_tasks",
    label: "暂停或恢复任务巡检",
    description: "短期暂停或恢复指定任务的半小时巡检与空转告警（任务仍在跟踪清单里，实时回复与交卷仍会转发）。元素可写任务编号如 '733'、'frontend/web-mono#23'，或写 'all' 表示全部。",
    parameters: {
      type: "object",
      properties: {
        pause: {
          type: "array",
          items: { type: "string" },
          description: "要暂停巡检的任务列表（元素为 '733'、'项目路径#编号' 或 'all'）",
        },
        resume: {
          type: "array",
          items: { type: "string" },
          description: "要恢复巡检的任务列表（元素为 '733'、'项目路径#编号' 或 'all'）",
        },
      },
    },
  },
  {
    name: "untrack_tasks",
    label: "彻底移出跟踪清单",
    description: "将指定任务彻底移出跟踪清单（永久停止跟踪与巡检，不关闭 GitLab issue，不支持一次性移出全部）。",
    parameters: {
      type: "object",
      properties: {
        tasks: {
          type: "array",
          items: {
            type: "object",
            properties: {
              iid: { type: "integer" },
              project: { type: "string" },
            },
            required: ["iid"],
          },
          description: "要彻底停止跟踪的任务列表",
        },
      },
      required: ["tasks"],
    },
  },
  {
    name: "set_quiet_mode",
    label: "设置或解除全局临时静音",
    description: "设置或解除私聊全局临时静音（mute/unmute），支持截止时间 until 与静音范围 scope(patrol/all)。",
    parameters: {
      type: "object",
      properties: {
        action: { type: "string", enum: ["mute", "unmute"], description: "mute 开启静音或 unmute 解除静音" },
        until: { type: "string", description: "可选，本地 ISO 截止时间，如 2026-12-30T09:00:00" },
        scope: { type: "string", enum: ["patrol", "all"], description: "patrol 仅停巡检告警，all 暂存全部通知" },
        reason: { type: "string", description: "可选，静音原因" },
      },
      required: ["action"],
    },
  },
  {
    name: "relay_to_task",
    label: "转交消息给任务调度者",
    description: "将用户原话、指令或答复转交给指定 GitLab 任务的调度者。mode 仅在用户明确开工时用 deliver、明确修 bug 时用 debug，其余一律 analyze。",
    parameters: {
      type: "object",
      properties: {
        iid: { type: "integer", description: "目标任务 issue 编号" },
        message: { type: "string", description: "转交给该任务的指令或原话" },
        project: { type: "string", description: "可选，GitLab 项目路径" },
        mode: { type: "string", enum: ["analyze", "deliver", "debug"], description: "默认 analyze" },
      },
      required: ["iid", "message"],
    },
  },
  {
    name: "reopen_task",
    label: "重新打开已关闭的 GitLab 任务",
    description: "将指定已关闭的 GitLab issue 重新打开并恢复跟踪（仅当用户明确要求重新打开/重开该任务时调用；若用户同时交代了要处理的问题或指令，重开后再调 relay_to_task 转交）。",
    parameters: {
      type: "object",
      properties: {
        iid: { type: "integer", description: "要重新打开的 GitLab issue 编号" },
        project: { type: "string", description: "可选，GitLab 项目路径（如 frontend/web-mono）" },
      },
      required: ["iid"],
    },
  },
  {
    name: "create_task",
    label: "新建 GitLab 需求单",
    description: "新建 GitLab 需求单。mode 仅在用户明确开工时用 deliver、明确修 bug 时用 debug，默认 analyze。",
    parameters: {
      type: "object",
      properties: {
        title: { type: "string", description: "不超过 30 字的中文短语概括需求对象" },
        description: { type: "string", description: "可选，需求说明" },
        mode: { type: "string", enum: ["analyze", "deliver", "debug"], description: "默认 analyze" },
      },
      required: ["title"],
    },
  },
  {
    name: "list_memory",
    label: "查询长期记忆目录",
    description: "列出共用长期记忆库项目、某项目条目或按关键词检索记忆（只读）。",
    parameters: {
      type: "object",
      properties: {
        project: { type: "string", description: "可选，如 _global 或项目目录名" },
        query: { type: "string", description: "可选，检索关键词" },
      },
    },
  },
  {
    name: "read_memory",
    label: "读取单条长期记忆",
    description: "读取指定项目下某条长期记忆的完整内容（只读）。",
    parameters: {
      type: "object",
      properties: {
        project: { type: "string", description: "项目目录名或 _global" },
        file: { type: "string", description: "文件名，如 build-cache-rule.md" },
      },
      required: ["project", "file"],
    },
  },
  {
    name: "save_memory",
    label: "保存或更新长期记忆",
    description: "新增或更新单条长期记忆并自动更新 MEMORY.md 与同步推送。",
    parameters: {
      type: "object",
      properties: {
        project: { type: "string", description: "_global 或项目目录名" },
        file: { type: "string", description: "英文短横线文件名，如 build-cache-rule.md" },
        title: { type: "string", description: "索引短标题" },
        summary: { type: "string", description: "索引一句话说明（≤80字）" },
        content: { type: "string", description: "精简 Markdown 正文（不含 frontmatter，建议 ≤2KB）" },
        description: { type: "string", description: "可选，默认同 summary" },
        type: { type: "string", enum: ["user", "feedback", "project", "reference"], description: "默认 feedback" },
        anchors: { type: "array", items: { type: "string" }, description: "可选，绑定的仓库相对路径" },
        create_project: { type: "boolean", description: "可选，仅确需新建项目目录时传 true" },
      },
      required: ["project", "file", "title", "summary", "content"],
    },
  },
  {
    name: "delete_memory",
    label: "删除长期记忆",
    description: "删除单条长期记忆并同步清理索引与推送。",
    parameters: {
      type: "object",
      properties: {
        project: { type: "string", description: "_global 或项目目录名" },
        file: { type: "string", description: "文件名" },
      },
      required: ["project", "file"],
    },
  },
  {
    name: "list_direct_agents",
    label: "查看直连 Agent 与会话",
    description: "查看已配置的直连 Agent 预设、本地工作区与存活直连会话（只读，仅私聊）。",
    privateOnly: true,
    parameters: { type: "object", properties: {} },
  },
  {
    name: "run_direct_agent",
    label: "直连本机 Agent 执行任务",
    description: "不建 GitLab issue，直接在本机仓库拉起或续聊独立 Herdr Agent 会话执行任务（仅私聊）。",
    privateOnly: true,
    parameters: {
      type: "object",
      properties: {
        workspace: { type: "string", description: "可选，本地仓库名或别名；留空用默认通用目录" },
        instruction: { type: "string", description: "给直连 Agent 的消息或任务说明" },
        agent: { type: "string", description: "可选，预设名，留空用默认 direct" },
        session_id: { type: "string", description: "可选，续聊指定存活会话如 d1" },
        new_session: { type: "boolean", description: "可选，是否强制开新会话，默认 false" },
      },
      required: ["instruction"],
    },
  },
  {
    name: "inspect_direct_session",
    label: "查看直连会话状态",
    description: "查看直连 Agent 终端的当前状态与最近屏幕输出（只读，仅私聊）。",
    privateOnly: true,
    parameters: {
      type: "object",
      properties: {
        session_id: { type: "string", description: "可选，会话 ID 如 d1" },
        workspace: { type: "string", description: "可选，工作区名" },
        lines: { type: "integer", description: "可选，读取屏幕行数，默认 40" },
      },
    },
  },
  {
    name: "clear_direct_session",
    label: "清空直连会话上下文",
    description: "原地清空指定存活直连会话的对话上下文，保留原窗口与会话 ID（仅私聊）。",
    privateOnly: true,
    parameters: {
      type: "object",
      properties: {
        session_id: { type: "string", description: "可选，会话 ID 如 d1" },
        workspace: { type: "string", description: "可选，工作区名" },
      },
    },
  },
  {
    name: "close_direct_session",
    label: "关闭直连会话",
    description: "关闭指定或全部直连 Agent 终端会话（仅私聊）。",
    privateOnly: true,
    parameters: {
      type: "object",
      properties: {
        session_id: { type: "string", description: "可选，会话 ID（如 d1）或 all" },
        workspace: { type: "string", description: "可选，工作区名" },
      },
    },
  },
];

function invokeBridge(socketPath, token, name, args, signal) {
  return new Promise((resolve, reject) => {
    if (!socketPath || !token) {
      reject(new Error("HWF_SECRETARY_TOOL_SOCK / HWF_SECRETARY_TOOL_TOKEN not configured"));
      return;
    }
    const payload = Buffer.from(JSON.stringify({ name, args: args || {} }), "utf8");
    const req = http.request(
      {
        socketPath,
        path: "/tool",
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Content-Length": payload.length,
          Authorization: `Bearer ${token}`,
        },
      },
      (res) => {
        const chunks = [];
        res.on("data", (chunk) => chunks.push(chunk));
        res.on("end", () => {
          const text = Buffer.concat(chunks).toString("utf8");
          resolve({ statusCode: res.statusCode || 500, text });
        });
      }
    );
    req.on("error", (err) => reject(err));
    if (signal) {
      const onAbort = () => req.destroy(new Error("aborted"));
      if (signal.aborted) {
        onAbort();
        return;
      }
      signal.addEventListener("abort", onAbort, { once: true });
      req.on("close", () => signal.removeEventListener("abort", onAbort));
    }
    req.write(payload);
    req.end();
  });
}

export default function (pi) {
  const socketPath = process.env.HWF_SECRETARY_TOOL_SOCK || "";
  const token = process.env.HWF_SECRETARY_TOOL_TOKEN || "";
  const chatType = (process.env.HWF_SECRETARY_CHAT_TYPE || "private").toLowerCase();

  for (const spec of TOOL_SPECS) {
    if (spec.privateOnly && chatType === "group") {
      continue;
    }
    pi.registerTool({
      name: spec.name,
      label: spec.label,
      description: spec.description,
      promptSnippet: spec.description,
      parameters: spec.parameters,
      async execute(_toolCallId, params, signal) {
        try {
          const res = await invokeBridge(socketPath, token, spec.name, params, signal);
          const isErr = res.statusCode >= 400;
          return {
            content: [{ type: "text", text: res.text || "{}" }],
            details: { statusCode: res.statusCode },
            ...(isErr ? { isError: true } : {}),
          };
        } catch (err) {
          return {
            content: [{ type: "text", text: JSON.stringify({ ok: false, error: "bridge_error", detail: String(err) }) }],
            details: { error: String(err) },
            isError: true,
          };
        }
      },
    });
  }
}
