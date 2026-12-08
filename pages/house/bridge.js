// 与主仓 src/house-web/core/diagnostic-export.mjs 同步，供 Sidecar 离线时使用。
import { formatDiagnosticLog } from "./diagnostic-export.js"

const root = document.getElementById("house-console")
const bridge = window.AstrBotPluginView ?? window.AstrBotPluginPage

function consoleTransport(bridge) {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  const session = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("")

  const adapterLogs = {
    fetchRecent() {
      return bridge.apiGet("house/adapter-logs")
    },
    subscribe(onEntry) {
      let closed = false
      let subscription
      let retry
      const unsubscribe = id => bridge.unsubscribeSSE(id).catch(() => {})
      const reconnect = () => {
        if (closed || retry != null) return
        retry = setTimeout(() => {
          retry = undefined
          connect()
        }, 1_000)
      }
      function connect() {
        if (subscription) void unsubscribe(subscription)
        subscription = undefined
        void bridge.subscribeSSE("house/events", {
          onMessage: ({ eventType, raw }) => {
            if (closed || eventType !== "adapter_log") return
            try { onEntry(JSON.parse(raw)) } catch { /* 跳过损坏的事件。 */ }
          },
          onClose: reconnect,
          onError: reconnect,
        }, { session, adapterOnly: "1" }).then(id => {
          if (closed) return unsubscribe(id)
          subscription = id
        }).catch(reconnect)
      }
      connect()
      return () => {
        closed = true
        clearTimeout(retry)
        if (subscription) void unsubscribe(subscription)
      }
    },
  }

  let updateConsumed = false
  const sidecarUpdate = {
    getStatus() {
      updateConsumed = true
      return bridge.apiGet("house/update")
    },
    check({ requestId }) {
      return bridge.apiPost("house/update-action", { action: "check", requestId })
    },
    apply({ candidateId, requestId }) {
      return bridge.apiPost("house/update-action", { action: "apply", candidateId, requestId })
    },
    async dismiss({ candidateId }) {
      await bridge.apiPost("house/update-action", { action: "dismiss", candidateId })
    },
    async ignoreVersion({ candidateId }) {
      await bridge.apiPost("house/update-action", { action: "ignore", candidateId })
    },
    recover({ requestId }) {
      return bridge.apiPost("house/update-action", { action: "recover", requestId })
    },
    subscribe(onChange) {
      let closed = false
      let connectedOnce = false
      let subscription
      let retry
      const unsubscribe = id => bridge.unsubscribeSSE(id).catch(() => {})
      const reconnect = () => {
        if (closed || retry != null) return
        retry = setTimeout(() => {
          retry = undefined
          connect()
        }, 1_000)
      }
      function connect() {
        if (subscription) void unsubscribe(subscription)
        subscription = undefined
        void bridge.subscribeSSE("house/events", {
          onOpen: () => {
            if (closed) return
            if (connectedOnce) onChange()
            connectedOnce = true
          },
          onMessage: ({ eventType }) => {
            if (!closed && eventType === "sidecar_update") onChange()
          },
          onClose: reconnect,
          onError: reconnect,
        }, { session, adapterOnly: "1" }).then(id => {
          if (closed) return unsubscribe(id)
          subscription = id
        }).catch(reconnect)
      }
      connect()
      return () => {
        closed = true
        clearTimeout(retry)
        if (subscription) void unsubscribe(subscription)
      }
    },
  }

  return {
    adapterLogs,
    sidecarUpdate,
    wasUpdateConsumed: () => updateConsumed,
    async fetch(url, init) {
      const signal = init?.signal
      signal?.throwIfAborted()
      const route = url.slice("/api/house/".length)
      const body = init?.body == null ? undefined : JSON.parse(init.body)
      const { httpStatus: status, body: json, png } = await bridge.apiPost("house/request", {
        session, route, method: init?.method ?? "GET", body,
      })
      signal?.throwIfAborted()
      if (status === 204) return new Response(null, { status })
      if (typeof png === "string") {
        const content = Uint8Array.from(atob(png), char => char.charCodeAt(0))
        return new Response(content, { status, headers: { "Content-Type": "image/png" } })
      }
      return new Response(JSON.stringify(json), { status, headers: { "Content-Type": "application/json" } })
    },

    eventSource() {
      const listeners = new Map()
      let closed = false
      let subscription
      const unsubscribe = id => bridge.unsubscribeSSE(id).catch(() => {})
      const events = {
        onopen: null,
        onerror: null,
        addEventListener(type, listener) {
          listeners.set(type, listener)
        },
        close() {
          closed = true
          listeners.clear()
          if (subscription) void unsubscribe(subscription)
        },
      }
      const onError = () => {
        if (!closed) events.onerror?.(new Event("error"))
      }
      void bridge.subscribeSSE("house/events", {
        onOpen: () => {
          if (!closed) events.onopen?.(new Event("open"))
        },
        onMessage: ({ eventType, raw }) => {
          if (closed) return
          if (eventType === "youabode.disconnect") onError()
          else listeners.get(eventType)?.(new MessageEvent(eventType, { data: raw }))
        },
        onClose: onError,
        onError,
      }, { session }).then(id => {
        if (closed) return unsubscribe(id)
        subscription = id
      }).catch(onError)
      return events
    },
  }
}

async function start() {
  await bridge.ready()
  const { source } = await bridge.apiGet("house/bundle")
  // 使用 Sidecar 随发行包提供的前端程序，房屋界面和业务逻辑只维护一份。
  const url = URL.createObjectURL(new Blob([source], { type: "text/javascript" }))
  try {
    const { mountHouseConsole } = await import(url)
    if (typeof mountHouseConsole !== "function") {
      throw new Error("请先升级筑由 Sidecar")
    }
    const transport = consoleTransport(bridge)
    const unmount = mountHouseConsole(root, transport)
    window.addEventListener("pagehide", unmount, { once: true })
    // 兼容旧版 Sidecar bundle（未消费 sidecarUpdate）：若离线或有新版本，提供宿主级最小恢复/更新栏。
    setTimeout(() => {
      if (transport.wasUpdateConsumed()) return
      void bridge.apiGet("house/update").then(info => {
        if (!info || info.mode !== "managed") return
        if (info.service !== "offline" && info.notice !== "eligible") return
        const bar = document.createElement("div")
        if (bar.style) {
          Object.assign(bar.style, {
            position: "fixed", top: "8px", right: "12px", zIndex: "9999", display: "flex", gap: "8px",
            alignItems: "center", padding: "8px 12px", borderRadius: "8px", background: "#fff",
            border: "1px solid #d4d4d8", boxShadow: "0 4px 12px rgba(0,0,0,0.12)", fontSize: "13px",
          })
        }
        const label = document.createElement("span")
        label.textContent = info.service === "offline"
          ? "房屋服务离线（旧版控制台）"
          : `发现新版本 v${info.candidate?.version ?? ""}`
        const action = document.createElement("button")
        action.textContent = info.candidate && info.can?.apply ? "下载并更新" : "重试启动"
        action.addEventListener("click", async () => {
          action.disabled = true
          try {
            if (info.candidate && info.can?.apply) {
              await bridge.apiPost("house/update-action", {
                action: "apply", candidateId: info.candidate.id, requestId: `legacy-${Date.now()}`,
              })
              label.textContent = "正在更新，请稍候刷新页面"
            } else if (info.can?.recover) {
              await bridge.apiPost("house/update-action", { action: "recover", requestId: `legacy-${Date.now()}` })
              label.textContent = "正在恢复启动，请稍候刷新页面"
            }
          } catch {
            label.textContent = "操作失败，请下载诊断日志排查"
          }
        })
        bar.append(label, action)
        root.append(bar)
      }).catch(() => {})
    }, 500)
  } finally {
    URL.revokeObjectURL(url)
  }
}

void start().catch(error => {
  const status = root.querySelector("[role=status]")
  status.textContent = error instanceof Error && error.message === "请先升级筑由 Sidecar"
    ? error.message
    : "房屋控制台加载失败，请确认筑由插件已启用、房屋服务已启动，再刷新此页。"
  if (!bridge) return
  const download = document.createElement("button")
  download.textContent = "下载诊断日志"
  download.addEventListener("click", async () => {
    download.disabled = true
    download.textContent = "正在打包…"
    try {
      const adapter = await bridge.apiGet("house/adapter-logs")
      const { text, filename } = formatDiagnosticLog({ summary: null, coreEntries: [], adapterInfo: adapter,
        adapterEntries: adapter.entries })
      const url = URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" }))
      Object.assign(document.createElement("a"), { href: url, download: filename }).click()
      setTimeout(() => URL.revokeObjectURL(url), 1_000)
      status.textContent = "诊断日志已下载"
    } catch {
      status.textContent = "诊断日志导出失败，请稍后重试"
    } finally {
      download.disabled = false
      download.textContent = "下载诊断日志"
    }
  })
  const retry = document.createElement("button")
  retry.textContent = "重新检测并启动"
  if (retry.style) retry.style.marginLeft = "8px"
  retry.addEventListener("click", async () => {
    retry.disabled = true
    retry.textContent = "正在重试…"
    try {
      const info = await bridge.apiGet("house/update")
      if (info?.mode === "managed" && info.candidate && info.can?.apply) {
        await bridge.apiPost("house/update-action", {
          action: "apply", candidateId: info.candidate.id, requestId: `fallback-apply-${Date.now()}`,
        })
        status.textContent = `正在下载并应用 v${info.candidate.version}，请稍候刷新此页。`
      } else if (info?.mode === "managed" && info.can?.recover) {
        await bridge.apiPost("house/update-action", { action: "recover", requestId: `fallback-${Date.now()}` })
        status.textContent = "已触发恢复启动，请稍候片刻后刷新此页。"
      } else if (info?.mode === "managed" && info.can?.check) {
        await bridge.apiPost("house/update-action", { action: "check", requestId: `fallback-${Date.now()}` })
        status.textContent = "已触发检查更新，请稍候再次点击此按钮下载并启动。"
      } else {
        window.location.reload()
      }
    } catch {
      status.textContent = "重试失败，请检查网络或下载诊断日志排查。"
    } finally {
      retry.disabled = false
      retry.textContent = "重新检测并启动"
    }
  })
  root.append(download, retry)
})
