export const HOUSE_LOG_MAX_BYTES = 1_887_436

const pad = (number, width = 2) => String(number).padStart(width, '0')
const day = (date, sep) => [pad(date.getFullYear(), 4), pad(date.getMonth() + 1), pad(date.getDate())].join(sep)
const time = (date, sep) => [pad(date.getHours()), pad(date.getMinutes()), pad(date.getSeconds())].join(sep)

function entryLine(entry) {
  const date = new Date(entry.ts)
  const meta = Object.entries(entry.meta ?? {}).map(([key, value]) => `${key}=${value}`)
  return [`${day(date, '-')} ${time(date, ':')}.${pad(date.getMilliseconds(), 3)}`,
    `[${entry.level.toUpperCase().padEnd(5)}]`, `[${entry.source}/${entry.module}]`,
    entry.req && `[req=${entry.req.slice(0, 8)}]`, entry.scope && `[scope=${entry.scope.slice(0, 8)}]`, entry.msg, ...meta]
    .filter(Boolean).join(' ') + '\n'
}

export function formatDiagnosticLog({ summary, coreEntries, adapterInfo, adapterEntries,
  maxBytes = HOUSE_LOG_MAX_BYTES, now = new Date() }) {
  const offset = -now.getTimezoneOffset()
  const zone = `${offset < 0 ? '-' : '+'}${pad(Math.floor(Math.abs(offset) / 60))}:${pad(Math.abs(offset) % 60)}`
  const mode = adapterInfo?.hostMode === 'managed' ? 'managed（托管内置 Sidecar）'
    : adapterInfo?.hostMode === 'external' ? 'external（连接外置 Sidecar）' : 'standalone（独立 WebUI）'
  const plugin = adapterInfo ? `${adapterInfo.adapterName} ${adapterInfo.adapterVersion}` : '无（独立 WebUI）'
  const debug = summary?.debug
  const minutes = Math.max(0, Math.ceil(((debug?.expiresAt ?? 0) - now.getTime()) / 60_000))
  const level = debug?.enabled ? `debug（剩余 ${minutes} 分钟）` : 'info（详细追踪: 关闭）'
  const yes = value => value ? '是' : '否'
  const layout = summary ? `${summary.publishedRev === null ? '未发布' : `已发布 (rev=${summary.publishedRev})`} / 房间数=${summary.roomCount} / 作息=${summary.scheduleEnabled ? '已启用' : '未启用'} / 当前免打扰=${yes(summary.dnd)}` : '离线不可达'
  const version = summary ? `${summary.version} (Node ${summary.nodeVersion} / ${summary.platform}-${summary.arch})` : '离线不可达'
  const lines = [...coreEntries, ...adapterEntries].sort((a, b) => a.ts - b.ts).map(entryLine)
  const head = range => `=== 筑由（YouAbode）诊断日志 ===
导出时间: ${day(now, '-')} ${time(now, ':')} ${zone}
隐私声明: 本文件已自动脱敏，请再次确认不含聊天正文、提示词、密钥或原始账号，方可用于提交 Bug 反馈。

[运行环境]
主仓版本: ${version}
运行模式: ${mode}
协议版本: v${summary?.apiMajor ?? 1} (ready=${summary?.ready ?? false})
启用能力: ${summary?.features.join(', ') || '无'}
适配插件: ${plugin}
日志级别: ${level}

[房屋快照摘要]
户型状态: ${layout}
代收队列: 活跃会话=${summary?.activeSessions ?? 0} / 待补发总数=${summary?.pendingCount ?? 0}
日志范围: ${range}

=== 运行流水（按时间正序） ===
`
  const encoder = new TextEncoder()
  const bytes = value => encoder.encode(value).length
  const sizes = lines.map(bytes)
  let size = sizes.reduce((total, count) => total + count, 0)
  let dropped = 0
  let header = head(`共 ${lines.length} 条（主仓 ${coreEntries.length} 条 + 适配层 ${adapterEntries.length} 条，保留全部）`)
  while (bytes(header) + size > maxBytes && dropped < lines.length) {
    size -= sizes[dropped++]
    header = head(`已按 1.8 MiB 上限截断，保留最新 ${lines.length - dropped} 条（已省略更早的 ${dropped} 条）`)
  }
  if (bytes(header) + size > maxBytes) throw new RangeError('Diagnostic summary exceeds byte limit')
  return { filename: `youabode-diag-${day(now, '')}-${time(now, '')}.log`, text: header + lines.slice(dropped).join('') }
}
