const byId = id => document.getElementById(id)
const candidatesUrl = '/api/v3/memory-intelligence/candidates'
const scopeFields = ['project_id', 'repository', 'actor', 'execution_mode', 'commit_sha']
const bindingFields = ['candidate_digest', 'revision', 'predecessor_id', 'source_fingerprint']
const reviewable = new Set(['conflict', 'awaiting_approval', 'awaiting_evidence'])
const session = await fetch('/api/v3/auth/session').then(response => response.json())

let current
let offset = 0

function pick(fields, record) {
  return Object.fromEntries(fields.map(field => [field, record[field]]))
}

async function request(path, body) {
  const url = new URL(path, location.origin)
  const repository = byId('repository').value.trim()
  if (repository) url.searchParams.set('repository', repository)
  const options = body === undefined ? {} : {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token},
    body: JSON.stringify(body),
  }
  const response = await fetch(url, options)
  const data = await response.json()
  if (!response.ok) throw Error(data.message || data.code || String(response.status))
  return data
}

function action(callback) {
  return async event => {
    event.preventDefault()
    try {
      await callback()
    } catch (error) {
      byId('status').textContent = error.message
    }
  }
}

async function load(append = false) {
  if (!append) {
    offset = 0
    byId('list').replaceChildren()
    byId('review').hidden = true
  }
  const {candidates} = await request(candidatesUrl + '?limit=40&offset=' + offset)
  for (const candidate of candidates) {
    const item = document.createElement('li')
    const button = document.createElement('button')
    button.textContent = [candidate.kind, candidate.status, candidate.candidate_id].join(' · ')
    button.onclick = action(() => show(candidate.candidate_id))
    item.append(button)
    byId('list').append(item)
  }
  offset += candidates.length
  byId('more').hidden = candidates.length !== 40
  byId('status').textContent = '已加载 ' + offset + ' 条候选'
}

function field(label, value) {
  const name = document.createElement('dt')
  const content = document.createElement('dd')
  const pre = document.createElement('pre')
  name.textContent = label
  pre.textContent = typeof value === 'string' ? value : JSON.stringify(value, null, 2)
  content.append(pre)
  byId('details').append(name, content)
}

async function show(id) {
  current = await request(candidatesUrl + '/' + id)
  byId('details').replaceChildren()
  byId('review').hidden = false
  field('候选类型与提案', current.payload)
  field('适用范围', pick(scopeFields, current))
  field('来源证据', current.observation)
  field('来源状态', current.source_revoked ? '已撤销' : '可用')
  field('当前前驱', current.predecessor || '无')
  field('风险与问题', [current.risk, ...current.issues])
  field('独立成功支持', current.support)
  field('精确审批绑定', pick(bindingFields, current))
  field('审阅期限', current.expires_at)
  field('候选状态', current.status)
  if (current.formal_status) field('正式记忆状态', current.formal_status)
  field('审批记录', current.reviews)
  byId('approve').disabled = !['conflict', 'awaiting_approval'].includes(current.status)
  byId('reject').disabled = byId('reconsider').disabled = !reviewable.has(current.status)
}

async function decide(choice) {
  const binding = {...pick(bindingFields, current), scope: pick(scopeFields, current)}
  let operation = 'reconsider'
  if (choice !== 'reconsider') {
    operation = 'review'
    binding.reason = byId('reason').value.trim()
    if (!binding.reason) throw Error('请输入审阅理由')
    binding.decision = choice
  }
  await request(candidatesUrl + '/' + current.candidate_id + '/' + operation, binding)
  await show(current.candidate_id)
  byId('status').textContent = '当前状态 ' + current.status
}

byId('scope').onsubmit = action(() => load())
byId('more').onclick = action(() => load(true))
for (const choice of ['approve', 'reject', 'reconsider']) {
  byId(choice).onclick = action(() => decide(choice))
}
try {
  await load()
} catch (error) {
  byId('status').textContent = error.message
}
