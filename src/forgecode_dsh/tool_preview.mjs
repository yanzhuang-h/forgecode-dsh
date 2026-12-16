// Text returned by the pinned dsh runtime, after downstream policies. Never
// shorten an edit, approval, error, non-text block or structured tool value.
const estimate = text => 4 + Math.ceil(text.length / 4)

// Use only definitions in the returned lines. Match a Python identifier, never
// a call, comment or substring. This is an indentation heuristic, not a parser.
function focusedWindow(body, symbols, room, includeContext) {
  const definition = /^\d+: ([ \t]*)(?:async[ \t]+)?def[ \t]+([A-Za-z_]\w*)[ \t]*\(/
  for (let start = 0; start < body.length; start++) {
    const match = definition.exec(body[start])
    if (!match || !symbols.has(match[2])) continue
    let end = start
    while (end < body.length && body[end].length + 1 <= room) {
      const code = body[end].slice(body[end].indexOf(': ') + 2)
      // Include multiline signatures and stop at a peer or enclosing block.
      const indent = code.search(/\S/)
      if (end > start && indent >= 0 && indent <= match[1].length && code[indent] !== ')') break
      room -= body[end++].length + 1
    }
    if (end === start) return null
    // A decorator matters for methods. Prefer the body when space is tight.
    while (start && /^\d+: [ \t]*@/.test(body[start - 1]) && body[start - 1].length + 1 <= room) {
      room -= body[--start].length + 1
    }
    // Keep callers and nearby definitions in the unused part of the window.
    // Only extend at either edge, never synthesize a line or skip one in the middle.
    if (includeContext) {
      while (true) {
        const left = start > 0 && body[start - 1].length + 1 <= room
        if (left) room -= body[--start].length + 1
        const right = end < body.length && body[end].length + 1 <= room
        if (right) room -= body[end++].length + 1
        if (!left && !right) break
      }
    }
    return { start, end }
  }
  return null
}

function readWindow(text, capacity, symbols, includeContext) {
  const notice = '[ForgeCode: lines omitted. Use read with offset and limit for a smaller range.]'
  const lines = text.split('\n')
  const start = lines.indexOf('<content>')
  if (start < 0 || lines.at(-1) !== '</content>') return notice
  const head = lines.slice(0, start + 1)
  const tail = ['</content>']
  // Each inserted line also consumes one newline.
  const space = capacity - head.join('\n').length - tail[0].length - 1
  let room = space - notice.length - 1
  if (room < 0) return notice
  const body = lines.slice(start + 1, -1).filter(line => /^\d+: /.test(line))
  if (symbols.size) {
    const before = '[ForgeCode: earlier lines omitted. Use read with offset and limit.]'
    const after = '[ForgeCode: later lines omitted. Use read with offset and limit.]'
    const available = space - before.length - after.length - 2
    const focus = focusedWindow(body, symbols, available, includeContext)
    if (focus) {
      // The original result may itself be a partial offset/limit read.
      if (focus.start || !body[0].startsWith('1: ')) head.push(before)
      if (focus.end < body.length || !lines.at(-2).startsWith('(End of file')) tail.unshift(after)
      return [...head, ...body.slice(focus.start, focus.end), ...tail].join('\n')
    }
  }
  // Preserve complete, numbered lines only. Dropping dsh's original EOF
  // footer avoids falsely implying the full file is visible.
  let lo = 0
  let hi = body.length - 1
  let left = true
  let right = true
  while (lo <= hi && (left || right)) {
    if (left && body[lo].length + 1 <= room) {
      room -= body[lo].length + 1
      head.push(body[lo++])
    } else left = false
    if (right && lo <= hi && body[hi].length + 1 <= room) {
      room -= body[hi].length + 1
      tail.push(body[hi--])
    } else right = false
  }
  return [...head, notice, ...tail.reverse()].join('\n')
}

function rows(text, capacity, name) {
  const notice = name === 'glob'
    ? '[ForgeCode: paths omitted. Narrow the glob pattern or path.]'
    : '[ForgeCode: matches omitted. Narrow the grep pattern or path.]'
  const lines = text.split('\n')
  let room = capacity - notice.length
  const kept = []
  function take(line) {
    if (line.length + 1 > room) return false
    kept.push(line)
    room -= line.length + 1
    return true
  }
  // Content-mode grep emits a heading per file. Include a heading and its
  // first complete match together before taking additional matches.
  if (name === 'grep' && /^Found \d+ match/.test(lines[0]) &&
      lines.some(line => /^Line \d+:/.test(line))) {
    take(lines[0])
    const groups = []
    let file
    for (const line of lines.slice(1)) {
      if (!line) continue
      if (/^Line \d+:/.test(line)) {
        if (file) file.matches.push(line)
      } else {
        file = { path: line, matches: [] }
        groups.push(file)
      }
    }
    for (const group of groups) {
      if (group.matches.length) take(group.path + '\n' + group.matches[0])
    }
    for (const group of groups) {
      const more = group.matches.slice(1)
      if (!more.length || !take(group.path + '\n' + more[0])) continue
      for (const line of more.slice(1)) {
        if (!take(line)) break
      }
    }
  } else {
    // glob and grep's file-list/count modes must never invent partial paths.
    for (const line of lines) if (line) take(line)
  }
  return [...kept, notice].join('\n')
}

// Each session remembers up to 64 recently clipped relative paths. There is no
// source cache. A follow-up always gets a fresh result from the ordinary read tool.
function adaptiveReads(budget, tests, probability) {
  const recovery = Math.min(100000, budget * 4)
  const testFiles = new Set(tests)
  const sessions = new WeakMap()
  return (session, file, size, atTarget) => {
    if (typeof file !== 'string' || !file || file.length > 4096) return budget
    let clipped = sessions.get(session)
    if (!clipped) {
      clipped = new Set()
      sessions.set(session, clipped)
    }
    const repeat = clipped.delete(file)
    if (repeat) clipped.add(file)
    const keepTest = testFiles.has(file) && size <= recovery
    if (repeat || keepTest) return recovery
    // A full reread pays for both the preview and the original result. Compare
    // the estimated tool text volumes only where full recovery fits.
    if (probability != null && size <= recovery) {
      const preview = atTarget()
      if (estimate(preview) + probability * size >= size) return recovery
    }
    clipped.add(file)
    if (clipped.size > 64) clipped.delete(clipped.values().next().value)
    return budget
  }
}

export function installPreviews(ctx, budget, focusSymbols, adaptivePreview = false, tests = [], probability = null) {
  if (!Number.isInteger(budget) || budget < 128 || budget > 100000) return
  const symbols = new Set(Array.isArray(focusSymbols) ? focusSymbols : [])
  const readBudget = adaptivePreview === true ? adaptiveReads(budget, tests, probability) : null
  ctx.on('tools/post-execute', async (exec, result, next) => {
    const decision = await next()
    if (decision.kind !== 'accept' || Object.hasOwn(decision, 'value') ||
        exec.parent || exec.host || result.isError ||
        !['read', 'grep', 'glob'].includes(exec.name)) return decision
    const content = decision.content ?? result.content
    if (!Array.isArray(content) || content.length !== 1 ||
        content[0].type !== 'text' || typeof content[0].text !== 'string') return decision
    const source = content[0].text
    const before = estimate(source)
    if (before <= budget) return decision
    const file = exec.arguments?.file_path
    let preview
    const atTarget = () => (preview ??= readWindow(source, (budget - 4) * 4, symbols, true))
    const limit = exec.name === 'read' && readBudget
      ? readBudget(exec.agent?.session ?? ctx, file, before, atTarget)
      : budget
    if (before <= limit) return decision
    const capacity = (limit - 4) * 4
    const text = exec.name === 'read'
      ? preview ?? readWindow(source, capacity, symbols, readBudget !== null)
      : rows(source, capacity, exec.name)
    // The SDK exposes this numeric extension in tool/result. The pinned
    // provider adapter forwards just the text block, checked on loopback.
    const forgecodePreview = { before, after: estimate(text) }
    return { ...decision, content: [{ ...content[0], text, forgecodePreview }] }
  }, { prepend: true })
}
