import { execFile } from 'node:child_process'
import { writeFileSync } from 'node:fs'
import { installPreviews } from './tool_preview.mjs'

// A Cordis tool guard narrows the SDK profile for this session.
// The host runs pytest separately. The model has no shell tool here.
export const name = 'forgecode-scope'
export const inject = ['tools']

function relative(path) {
  return typeof path === 'string' && path.length > 0 &&
    !path.startsWith('/') && !path.startsWith('~') &&
    !path.includes('\\') && !path.includes(':') &&
    !path.split('/').some(part => part === '..' || part.startsWith('.') && part !== '.')
}

// In the pinned Linux runtime the first session flush checks libc through
// process.report.getReport(). An open TCP peer can cause synchronous reverse
// DNS lookups there. Only omit network details from diagnostics during this
// one step in the private SDK process. Leave locks and model traffic intact.
function installReportScope(ctx) {
  if (process.platform !== 'linux') return
  let first = true
  ctx.on('agent/pre-step', async (_proposal, next) => {
    if (!first) return next()
    first = false
    let report
    try {
      report = process.report
      if (report?.excludeNetwork === false) report.excludeNetwork = true
      else report = undefined
    } catch { report = undefined }
    if (!report) return next()
    try {
      return await next()
    } finally {
      try { report.excludeNetwork = false } catch {}
    }
  }, { prepend: true })
}

// This hook wraps the built-in access policy. An ask has not been sent yet.
// Keep that exact decision on success, including any user approval requirement.
function installPreflight(ctx, file, config) {
  const passed = new WeakSet()
  const counters = { checked: 0, blocked: 0 }
  function record() {
    try { writeFileSync(config.output, JSON.stringify(counters), { mode: 0o600 }) } catch {}
  }
  record()
  const hints = new Map([
    ['syntax', 'Correct the Python syntax.'],
    ['large_expected', 'Derive large expected integers from the specification using exact arithmetic and boundary offsets.'],
    ['too_large', 'Keep the proposed test within 64 KiB.'],
    ['no_assert', 'Include a Python assert or a supported unittest assertion.'],
    ['invalid', 'Simplify the draft or stop if validation remains unavailable.'],
  ])
  async function inspect(content, signal) {
    if (typeof content !== 'string') return 'invalid'
    if (Buffer.byteLength(content, 'utf8') > 65536) return 'too_large'
    // Pass only source bytes on stdin. No project imports, shell, or inherited secrets.
    return new Promise(resolve => {
      const child = execFile(config.python, ['-I', '-B', '-S', config.script], {
        env: { LANG: 'C.UTF-8' }, signal, timeout: 2000, maxBuffer: 256, killSignal: 'SIGKILL',
      }, (err, stdout) => resolve(err ? 'invalid' : stdout))
      child.stdin.on('error', () => resolve('invalid'))
      child.stdin.end(content)
    })
  }
  ctx.on('tools/pre-execute', async (exec, next) => {
    const decision = await next()
    if ((decision.kind !== 'ask' && decision.kind !== 'allow') ||
        exec.parent || exec.host || exec.name !== 'write' ||
        exec.arguments?.file_path !== file || exec.arguments?.sandbox_permissions !== 'workspace-write') {
      return decision
    }
    const code = await inspect(exec.arguments.content, exec.signal).catch(() => 'invalid')
    counters.checked++
    if (code === 'ok') passed.add(exec)
    else counters.blocked++
    record()
    if (code === 'ok') return decision
    const hint = hints.get(code) ?? hints.get('invalid')
    return { kind: 'deny', reason: 'ForgeCode preflight: no file written. ' + hint }
  }, { prepend: true })
  // A missing check can never authorize a write, even if another plugin short-circuits.
  ctx.tools.guard(exec => exec.name === 'write' && !passed.has(exec)
    ? 'ForgeCode preflight unavailable. Stop without writing.' : undefined)
}

export function apply(ctx, {
  sources, tests, newTest, chat, toolBudget, focusSymbols, adaptivePreview, rereadProbability, review, preflight
}) {
  installReportScope(ctx)
  installPreviews(ctx, toolBudget, focusSymbols, adaptivePreview, tests, rereadProbability)
  if (preflight && !review && !chat && newTest) installPreflight(ctx, newTest, preflight)
  const files = new Set([...sources, ...tests])
  if (chat) {
    // Only a successful write makes a new path readable and editable.
    ctx.on('tools/result', (exec, result) => {
      if (exec.name === 'write' && result.isError === false) files.add(exec.arguments.file_path)
    })
  }
  ctx.tools.guard(exec => {
    const args = exec.arguments ?? {}
    if (exec.parent || exec.host) return 'ForgeCode requires a direct tool call'
    if (review) {
      // A review never reaches the repair or chat write rules, even for the local demo.
      const denied = 'ForgeCode review permits only relative glob, grep and listed file reads.'
      if (args.sandbox_permissions && args.sandbox_permissions !== 'read-only') return denied
      if (exec.name === 'read' && relative(args.file_path) && files.has(args.file_path)) return
      if (relative(args.path ?? '.')) {
        const pattern = exec.name === 'glob' ? args.pattern : (args.include ?? '*')
        if (['glob', 'grep'].includes(exec.name) && relative(pattern) &&
            /^[a-zA-Z0-9_.*?/-]+$/.test(pattern)) return
      }
      return denied
    }
    if (['glob', 'grep'].includes(exec.name)) {
      if (relative(args.path ?? '.') && (exec.name !== 'glob' || relative(args.pattern))) return
    }
    const file = args.file_path
    if (relative(file)) {
      if (exec.name === 'read' && files.has(file)) return
      if (args.sandbox_permissions === 'workspace-write') {
        if (exec.name === 'edit' && (sources.includes(file) || (chat && files.has(file)))) return
        if (exec.name === 'write' && !chat && file === newTest) return
        // Python also checks the full path policy before presenting each approval.
        if (chat && exec.name === 'write' && !files.has(file) &&
            /\.(py|js|ts|jsx|tsx|md|rs|go|java|css|html)$/i.test(file)) {
          return
        }
      }
    }
    if (chat) return 'Use a relative project path and request workspace-write for edit/write.'
    return 'ForgeCode only allows project search, listed Python files and one new regression test.'
  })
}
