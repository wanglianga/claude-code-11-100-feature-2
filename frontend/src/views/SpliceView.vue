<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { api, ALLOC_STATE, fmt, SPLICE_STATUS } from '../lib/api'
import { useAuth, useToast } from '../stores'

const auth = useAuth()
const toast = useToast()

const catalog = ref(null)
const meta = ref(null)
const orders = ref([])
const requirements = ref([])
const loading = ref(true)
const busy = ref('')
const evalResult = ref(null)
const evalError = ref('')
const activeOrder = ref(null)

const form = reactive({
  requirement_id: null,
  requirement_line_id: null,
  segment_tags: [],
  segment_net: {},   // tag -> 段净长（默认取实测，可裁短）
  connector_material: 'Q235方钢',
  policy: 'approval_reserve',
  planned_start_at: '',
  accepted: false,
  accept_note: '客户书面确认：允许出现搭接接头，接受有接头的外观',
})

const glueKey = ref('')
const inspectKey = ref('')
const inspectNote = ref('')
const cancelReason = ref('客户撤单')
const reviseTags = ref([])

const rules = computed(() => catalog.value?.rules || {})
const shortStock = computed(() => catalog.value?.short_stock || [])
const connectors = computed(() => catalog.value?.connectors || [])
const segBars = computed(() =>
  form.segment_tags.map((t) => shortStock.value.find((s) => s.tag === t)).filter(Boolean),
)

// 本地即时预览（与服务端同一套几何算法，最终以服务端复核为准）
const preview = computed(() => {
  const segs = segBars.value.map((b) => Number(form.segment_net[b.tag] ?? b.measured_length_mm))
  const lap = rules.value.lap_mm || 100
  if (segs.length < 2) return null
  const net = segs.reduce((a, b) => a + b, 0) - lap * (segs.length - 1)
  const finished = []
  const joints = []
  let cur = 0
  segs.forEach((netLen, i) => {
    const start = cur
    const end = start + netLen
    finished.push({ start, end })
    if (i > 0) joints.push({ start, end: finished[i - 1].end })
    cur = end - (i + 1 < segs.length ? lap : 0)
  })
  const z = rules.value.forbidden_zone || { start_mm: 1400, end_mm: 1600 }
  return {
    net,
    joints,
    jointCount: joints.length,
    anyForbidden: joints.some((j) => j.start < z.end_mm && j.end > z.start_mm),
  }
})

function jointForbidden(j) {
  const z = rules.value.forbidden_zone || { start_mm: 1400, end_mm: 1600 }
  return j.start < z.end_mm && j.end > z.start_mm
}

async function loadCatalog() {
  const [c, o, r, m] = await Promise.all([
    api('/splice/catalog'),
    api('/splice/orders'),
    api('/requirements'),
    api('/meta'),
  ])
  catalog.value = c
  meta.value = m
  orders.value = o.orders
  requirements.value = r.requirements
  if (!form.requirement_id && requirements.value.length) form.requirement_id = requirements.value[0].id
  if (activeOrder.value) {
    try {
      activeOrder.value = await api(`/splice/orders/${activeOrder.value.id}`)
    } catch {
      activeOrder.value = null
    }
  }
}

async function load() {
  loading.value = true
  try {
    await loadCatalog()
  } catch (e) {
    toast.bad(e.message)
  } finally {
    loading.value = false
  }
}

function toggleSegment(tag) {
  const idx = form.segment_tags.indexOf(tag)
  if (idx >= 0) {
    form.segment_tags.splice(idx, 1)
    delete form.segment_net[tag]
  } else if (form.segment_tags.length < 4) {
    form.segment_tags.push(tag)
    const bar = shortStock.value.find((s) => s.tag === tag)
    if (bar) form.segment_net[tag] = bar.measured_length_mm
  }
  evalResult.value = null
  evalError.value = ''
}

function moveSeg(from, to) {
  if (to < 0 || to >= form.segment_tags.length) return
  const arr = form.segment_tags
  const [x] = arr.splice(from, 1)
  arr.splice(to, 0, x)
  evalResult.value = null
}

function useTags(tags, msg) {
  if (tags.every((t) => shortStock.value.some((s) => s.tag === t))) {
    form.segment_tags = [...tags]
    form.segment_net = {}
    for (const t of tags) {
      const bar = shortStock.value.find((s) => s.tag === t)
      form.segment_net[t] = bar.measured_length_mm
    }
    evalResult.value = null
    toast.push(msg, 'info')
  } else {
    toast.bad('示例短料不在候选库存')
  }
}

const useExample = () => useTags(['S-Q235-1900-01', 'S-Q235-1200-01'], '已填入例题：1900 + 1200（接头 1800–1900，避开禁区）')
const useBadExample = () => useTags(['S-Q235-1600-01', 'S-Q235-1500-01'], '已填入反例：1600 + 1500（接头 1500–1600，落入禁接区）')

async function runEvaluate() {
  if (form.segment_tags.length < 2) {
    toast.bad('至少选择两段已验收短料')
    return
  }
  busy.value = 'eval'
  evalError.value = ''
  try {
    const ids = segBars.value.map((s) => s.bar_id)
    const nets = segBars.value.map((s) => Number(form.segment_net[s.tag] ?? s.measured_length_mm))
    evalResult.value = await api('/splice/evaluate', {
      method: 'POST',
      body: {
        requirement_id: form.requirement_id,
        requirement_line_id: form.requirement_line_id,
        segment_bar_ids: ids,
        segment_net_lengths: nets,
        connector_material: form.connector_material,
      },
    })
  } catch (e) {
    evalError.value = e.message
    toast.bad(e.message)
  } finally {
    busy.value = ''
  }
}

async function createOrder() {
  if (!form.accepted) {
    toast.bad('必须勾选「客户已确认有接头外观」才能生成拼接工单')
    return
  }
  if (!evalResult.value?.valid) {
    toast.bad('当前段序尚未通过复核，不能生成工单')
    return
  }
  busy.value = 'create'
  try {
    const body = {
      requirement_id: form.requirement_id,
      requirement_line_id: form.requirement_line_id,
      segment_bar_ids: segBars.value.map((s) => s.bar_id),
      segment_net_lengths: segBars.value.map((s) => Number(form.segment_net[s.tag] ?? s.measured_length_mm)),
      connector_material: form.connector_material,
      commitment_policy: form.policy,
      customer_accepted_joint_look: true,
      customer_accept_note: form.accept_note,
    }
    if (form.planned_start_at) body.planned_start_at = new Date(form.planned_start_at).toISOString()
    const order = await api('/splice/orders', { method: 'POST', body })
    toast.good(`拼接工单 ${order.code} 已生成（草稿）；接头 ${order.joint_count} 个`)
    evalResult.value = null
    form.segment_tags = []
    form.segment_net = {}
    form.accepted = false
    await loadCatalog()
    await openOrder(order)
  } catch (e) {
    toast.bad(e.message)
  } finally {
    busy.value = ''
  }
}

async function openOrder(order) {
  activeOrder.value = await api(`/splice/orders/${order.id}`)
  glueKey.value = `SPL-${order.id}-GLUE-${Math.random().toString(36).slice(2, 6).toUpperCase()}`
  inspectKey.value = `SPL-${order.id}-INSP-${Math.random().toString(36).slice(2, 6).toUpperCase()}`
  reviseTags.value = (order.segments || []).map((s) => s.tag)
  inspectNote.value = ''
}

async function act(kind) {
  if (!activeOrder.value) return
  busy.value = kind
  try {
    let res
    const id = activeOrder.value.id
    if (kind === 'approve') res = await api(`/splice/orders/${id}/approve`, { method: 'POST' })
    if (kind === 'reserve') res = await api(`/splice/orders/${id}/reserve`, { method: 'POST' })
    if (kind === 'pick') res = await api(`/splice/orders/${id}/pick`, { method: 'POST' })
    if (kind === 'glue') {
      res = await api(`/splice/orders/${id}/glue`, {
        method: 'POST',
        body: { idempotency_key: glueKey.value || `GLUE-${id}`, note: '实际胶接报工' },
      })
    }
    if (kind === 'inspect') {
      res = await api(`/splice/orders/${id}/inspect`, {
        method: 'POST',
        body: { passed: inspectPassed.value, idempotency_key: inspectKey.value || `INSP-${id}`, note: inspectNote.value },
      })
    }
    if (kind === 'ship') res = await api(`/splice/orders/${id}/ship`, { method: 'POST', body: {} })
    if (kind === 'cancel') res = await api(`/splice/orders/${id}/cancel`, { method: 'POST', body: { reason: cancelReason.value } })
    if (kind === 'expire') res = await api(`/splice/orders/${id}/expire`, { method: 'POST', body: { reason: '约定开工时刻已过', force: true } })
    if (kind === 'advance') res = await api(`/splice/orders/${id}/demo-advance-cure`, { method: 'POST' })
    const msg = {
      approve: '批准完成',
      reserve: '已一次性预留全部短料与连接件',
      pick: '已领取全部物料',
      glue: `胶接完成：固化 ${res?.cure_minutes ?? 30} 分钟`,
      inspect: res?.passed ? '接头验收通过，生成可签收成品' : '接头验收失败，进入成品处置',
      ship: '已发货',
      cancel: res?.note || '已撤单',
      expire: res?.notice || '已释放未领部分并通知重排',
      advance: '已推进固化计时（演示）：固化完成，可进行接头验收/发货',
    }[kind]
    toast.push(msg, kind === 'inspect' && !res?.passed ? 'bad' : 'good', 6500)
    await loadCatalog()
    if (activeOrder.value) await openOrder(activeOrder.value)
  } catch (e) {
    toast.bad(e.message)
  } finally {
    busy.value = ''
  }
}

const inspectPassed = ref(true)

async function revise() {
  if (!activeOrder.value) return
  busy.value = 'revise'
  try {
    const ids = reviseTags.value.map((t) => shortStock.value.find((s) => s.tag === t)?.bar_id).filter(Boolean)
    if (ids.length < 2) throw new Error('请选择至少两段可用短料')
    const order = await api(`/splice/orders/${activeOrder.value.id}/revise`, {
      method: 'POST',
      body: { segment_bar_ids: ids, connector_material: activeOrder.value.connector_material },
    })
    toast.good(`工单 ${order.code} 已按新段序复核通过`)
    await loadCatalog()
    await openOrder(order)
  } catch (e) {
    toast.bad(e.message)
  } finally {
    busy.value = ''
  }
}

function toggleRevise(tag) {
  const idx = reviseTags.value.indexOf(tag)
  if (idx >= 0) reviseTags.value.splice(idx, 1)
  else reviseTags.value.push(tag)
}

const countdown = computed(() => {
  const s = activeOrder.value?.timing?.cure_remaining_seconds
  if (!s) return ''
  return `${Math.floor(s / 60)} 分 ${s % 60} 秒`
})

const canApprove = computed(() => activeOrder.value?.status === 'draft' && auth.role === 'planner')
const canReserve = computed(() =>
  activeOrder.value?.status === 'approved' &&
  activeOrder.value?.commitment?.policy === 'approval_reserve' && auth.role === 'planner')
const canPick = computed(() =>
  (activeOrder.value?.status === 'reserved' || activeOrder.value?.status === 'approved') && auth.role === 'picker')
const canGlue = computed(() => activeOrder.value?.status === 'picked' && ['joiner', 'cutter'].includes(auth.role))
const canInspect = computed(() => activeOrder.value?.status === 'glued' && auth.role === 'inspector')
const canShip = computed(() => activeOrder.value?.status === 'inspection_passed' && ['planner', 'picker'].includes(auth.role))
const canRevise = computed(() => ['draft', 'approved'].includes(activeOrder.value?.status) && auth.role === 'planner')
const canCancel = computed(() =>
  ['approved', 'reserved', 'picked', 'glued', 'inspection_passed'].includes(activeOrder.value?.status) &&
  ['planner', 'picker'].includes(auth.role))
const canExpire = computed(() =>
  ['approved', 'reserved'].includes(activeOrder.value?.status) && ['planner', 'picker'].includes(auth.role))

onMounted(load)
</script>

<template>
  <div>
    <div class="page-head">
      <div class="grow">
        <h1>拼接制造与验收</h1>
        <p class="lead">
          合格短料搭接拼成较长的非承重装饰构件。每件净长 {{ rules.net_length_mm }}mm，最多
          {{ rules.max_joints }} 个搭接接头，搭接 {{ rules.lap_mm }}mm，每段净长不少于 {{ rules.min_segment_mm }}mm；
          构件 {{ rules.forbidden_zone?.start_mm }}–{{ rules.forbidden_zone?.end_mm }}mm 为禁接区；
          连接件必须匹配材质；胶接后固化 {{ rules.cure_minutes }} 分钟且接头验收通过才可发货。
          规则来自虚构客户确认，系统只校验与留痕，不判断真实结构安全。
        </p>
      </div>
      <button class="btn" @click="load">刷新</button>
    </div>

    <div v-if="loading" class="empty"><span class="spinner" /></div>
    <template v-else>
      <div class="grid g4" style="margin-bottom:16px">
        <div class="kpi"><div class="label">成品净长 / 最大接头</div>
          <div class="value" style="font-size:18px">{{ fmt(rules.net_length_mm) }}<span class="unit">mm</span></div>
          <div class="tiny muted">最多 {{ rules.max_joints }} 接头 · 搭接 {{ rules.lap_mm }}mm</div>
        </div>
        <div class="kpi"><div class="label">禁接区</div>
          <div class="value" style="font-size:18px">{{ rules.forbidden_zone?.start_mm }}–{{ rules.forbidden_zone?.end_mm }}<span class="unit">mm</span></div>
          <div class="tiny muted">接头覆盖区间不得相交</div>
        </div>
        <div class="kpi"><div class="label">已验收短料</div>
          <div class="value" style="color:#1a7f5a">{{ shortStock.length }}<span class="unit">根</span></div>
          <div class="tiny muted">仅已验收短料可作为拼接候选</div>
        </div>
        <div class="kpi"><div class="label">固化等待 / 接头验收</div>
          <div class="value" style="font-size:18px">{{ rules.cure_minutes }}<span class="unit">分钟</span></div>
          <div class="tiny muted">验收通过才可发货</div>
        </div>
      </div>

      <div class="card" style="margin-bottom:16px">
        <div class="card-head"><h3 class="grow">连接件库存（按材质匹配，数量 = 接头数）</h3></div>
        <div class="card-body tight">
          <table>
            <thead><tr><th>编号</th><th>材质</th><th>名称</th><th>入库</th><th>已预留</th><th>已耗用</th><th>可用</th></tr></thead>
            <tbody>
              <tr v-for="c in connectors" :key="c.id">
                <td class="mono small">{{ c.code }}</td>
                <td class="small">{{ c.material }}</td>
                <td class="small muted">{{ c.name }}</td>
                <td class="mono">{{ c.unit_qty }}</td>
                <td class="mono">{{ c.reserved_qty }}</td>
                <td class="mono">{{ c.consumed_qty }}</td>
                <td class="mono" :style="c.available_qty ? 'color:#1a7f5a' : 'color:#b3261e'">{{ c.available_qty }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- --------------------------------------------- 工艺方案编排 -->
      <div class="card" style="margin-bottom:16px">
        <div class="card-head">
          <div class="grow">
            <h3>工艺方案编排 · 选择实际短料并安排段序</h3>
            <div class="tiny muted" style="margin-top:2px">页面实时计算成品净长、搭接覆盖区间、接头数与连接件数量；以服务端复核为准。</div>
          </div>
          <button class="btn sm ghost" @click="useExample">填入 1900+1200 例题</button>
          <button class="btn sm ghost" @click="useBadExample">填入 1600+1500 反例</button>
        </div>
        <div class="card-body">
          <div class="grid g3" style="margin-bottom:12px">
            <div class="field">
              <label>关联需求</label>
              <select v-model.number="form.requirement_id">
                <option v-for="r in requirements" :key="r.id" :value="r.id">{{ r.code }} · {{ r.project }}</option>
              </select>
            </div>
            <div class="field">
              <label>连接件材质</label>
              <select v-model="form.connector_material">
                <option v-for="c in connectors" :key="c.id" :value="c.material">{{ c.material }}</option>
              </select>
            </div>
            <div class="field">
              <label>内部用料承诺协议</label>
              <select v-model="form.policy">
                <option v-for="p in catalog.policies" :key="p.key" :value="p.key">{{ p.label }}</option>
              </select>
            </div>
          </div>

          <div class="alert info small" style="margin-bottom:12px">
            <div class="t">{{ catalog.policies.find(p => p.key === form.policy)?.label }}：</div>
            {{ catalog.policies.find(p => p.key === form.policy)?.desc }}
          </div>

          <div class="small" style="font-weight:650;margin-bottom:6px">① 选择已验收短料（点击加入；再点一次移除）</div>
          <div class="row" style="gap:8px;margin-bottom:10px">
            <button
              v-for="s in shortStock"
              :key="s.bar_id"
              class="tag"
              :class="form.segment_tags.includes(s.tag) ? 'green' : 'outline'"
              style="cursor:pointer;padding:6px 10px"
              :disabled="s.status !== 'available'"
              @click="toggleSegment(s.tag)"
            >
              {{ s.tag }} · {{ s.measured_length_mm }}mm ·
              {{ s.status === 'available' ? (form.segment_tags.includes(s.tag) ? `第${form.segment_tags.indexOf(s.tag) + 1}段` : '可用') : '不可用' }}
            </button>
          </div>

          <div class="small" style="font-weight:650;margin-bottom:6px">② 段序（接头位置随顺序变化，可上下调整复核）</div>
          <div v-if="!form.segment_tags.length" class="small muted">尚未选择短料。</div>
          <div v-for="(tag, i) in form.segment_tags" :key="tag" class="scan-row" style="margin-bottom:6px">
            <span class="tag blue">#{{ i + 1 }}</span>
            <div class="grow">
              <b class="mono">{{ tag }}</b>
              <span class="tiny muted" style="margin-left:8px">实测 {{ shortStock.find(s => s.tag === tag)?.measured_length_mm }}mm</span>
            </div>
            <div class="field" style="max-width:150px">
              <label class="tiny">段净长（裁短）</label>
              <input v-model.number="form.segment_net[tag]" type="number" :min="rules.min_segment_mm"
                     :max="shortStock.find(s => s.tag === tag)?.measured_length_mm" />
            </div>
            <span class="tiny muted">搭接 {{ i > 0 ? rules.lap_mm : 0 }}mm</span>
            <button class="btn sm ghost" :disabled="i === 0" @click="moveSeg(i, i - 1)">上移</button>
            <button class="btn sm ghost" :disabled="i === form.segment_tags.length - 1" @click="moveSeg(i, i + 1)">下移</button>
            <button class="btn sm danger" @click="toggleSegment(tag)">移除</button>
          </div>

          <div v-if="preview" class="alert" :class="preview.net === rules.net_length_mm && !preview.anyForbidden ? 'info' : 'warn'" style="margin-top:10px">
            <div class="t">本地即时预览（服务端复核为最终依据）</div>
            成品净长 {{ preview.net }}mm（段净长 {{ segBars.map(s => Number(form.segment_net[s.tag] ?? s.measured_length_mm)).join(' + ') }} − 搭接 {{ rules.lap_mm }}×{{ preview.jointCount }}）；
            接头 {{ preview.jointCount }} 个：
            <span v-for="(j, i) in preview.joints" :key="i" class="mono">
              [{{ j.start }}–{{ j.end }}mm]
              <span style="color:#b3261e" v-if="jointForbidden(j)"> ← 落禁区</span>
            </span>；
            连接件 {{ preview.jointCount }} 个。
          </div>

          <div class="row" style="justify-content:flex-end;margin-top:12px">
            <button class="btn primary" :disabled="busy === 'eval' || form.segment_tags.length < 2" @click="runEvaluate">
              <span v-if="busy === 'eval'" class="spinner" />服务端复核
            </button>
          </div>

          <div v-if="evalError" class="alert bad small" style="margin-top:10px">{{ evalError }}</div>
        </div>
      </div>

      <!-- --------------------------------------------- 复核结果 -->
      <div v-if="evalResult" class="card" style="margin-bottom:16px;border-color:#c9dcf8">
        <div class="card-head" style="background:#f7faff">
          <div class="grow">
            <h3>复核结论</h3>
            <div class="tiny muted" style="margin-top:2px">{{ evalResult.material }} · 等级 {{ evalResult.grade }} · 连接件材质 {{ evalResult.connector_material }}</div>
          </div>
          <span class="tag" :class="evalResult.valid ? 'green' : 'red'">{{ evalResult.valid ? '通过：可生成工单' : '不通过：不得批准' }}</span>
        </div>
        <div class="card-body">
          <div class="grid g4" style="margin-bottom:12px">
            <div class="kpi"><div class="label">成品净长</div>
              <div class="value" style="font-size:18px" :style="evalResult.net_length_mm === evalResult.target_net_length_mm ? 'color:#1a7f5a' : 'color:#b3261e'">
                {{ fmt(evalResult.net_length_mm) }}<span class="unit">mm</span>
              </div>
            </div>
            <div class="kpi"><div class="label">接头数 / 连接件数</div>
              <div class="value" style="font-size:18px">{{ evalResult.joint_count }} / {{ evalResult.connector_count }}</div>
            </div>
            <div class="kpi"><div class="label">搭接覆盖区间</div>
              <div class="tiny mono" style="margin-top:6px">
                <div v-for="(j, i) in evalResult.joints" :key="i">
                  [{{ j.start_mm }}–{{ j.end_mm }}] {{ j.width_mm }}mm
                  <span :style="j.in_forbidden_zone ? 'color:#b3261e' : 'color:#1a7f5a'">{{ j.in_forbidden_zone ? '落入禁区' : '避开禁区' }}</span>
                </div>
              </div>
            </div>
            <div class="kpi"><div class="label">连接件可用</div>
              <div class="tiny" style="margin-top:6px">{{ evalResult.connector ? `${evalResult.connector.code} · 可用 ${evalResult.connector.available_qty}` : '无匹配连接件' }}</div>
            </div>
          </div>

          <table style="margin-bottom:12px">
            <thead><tr><th>段序</th><th>短料编号</th><th>实测</th><th>段净长</th><th>裁短</th><th>成品内覆盖</th><th>搭接</th></tr></thead>
            <tbody>
              <tr v-for="s in evalResult.segments" :key="s.seq">
                <td>#{{ s.seq }}</td>
                <td class="mono small">{{ s.tag }}</td>
                <td class="mono">{{ s.measured_length_mm }}</td>
                <td class="mono">{{ s.net_length_mm }}</td>
                <td class="mono">{{ s.trim_mm }}</td>
                <td class="mono small">{{ s.finished_start_mm }}–{{ s.finished_end_mm }}</td>
                <td class="mono small">{{ s.lap_from_previous_mm }}</td>
              </tr>
            </tbody>
          </table>

          <div v-if="evalResult.issues.length" class="alert bad small" style="margin-bottom:12px">
            <div class="t">不通过的原因</div>
            <div v-for="(i, k) in evalResult.issues" :key="k">· {{ i.message }}</div>
          </div>
          <div v-if="evalResult.swap_check" class="alert small" :class="evalResult.swap_check.valid ? 'good' : 'warn'" style="margin-bottom:12px">
            <span class="t">换序复核</span>
            {{ evalResult.swap_check.tags.join(' + ') }} → 接头
            <span class="mono">{{ evalResult.swap_check.joint_mm ? evalResult.swap_check.joint_mm.join('–') + 'mm' : '—' }}</span>
            · {{ evalResult.swap_check.valid ? '换序可行' : '换序仍在禁区，须重新取料' }}
          </div>

          <div v-if="evalResult.suggestions.length" class="alert info small" style="margin-bottom:12px">
            <span class="t">可行候选组合</span>
            <span v-for="(s, i) in evalResult.suggestions" :key="i" class="mono" style="margin-right:14px">
              {{ s.tags.join(' + ') }} → 接头 {{ s.joint_mm.join('–') }}
            </span>
          </div>

          <div class="grid g2" style="margin-bottom:12px">
            <div class="alert" :class="evalResult.comparison.short_stock_route.feasible ? 'info' : 'warn'">
              <div class="t">短料拼接路线</div>
              <div class="metric-line"><span>占用完整长材</span><span class="v">{{ evalResult.comparison.short_stock_route.whole_long_bar_occupied_mm }}mm</span></div>
              <div class="metric-line"><span>回用短料总长</span><span class="v">{{ evalResult.comparison.short_stock_route.short_stock_reused_mm }}mm</span></div>
              <div class="metric-line"><span>接头 / 连接件</span><span class="v">{{ evalResult.comparison.short_stock_route.joint_count }} / {{ evalResult.comparison.short_stock_route.connector_count }}</span></div>
              <div class="metric-line cost"><span>固化等待</span><span class="v">{{ evalResult.comparison.short_stock_route.cure_minutes }} 分钟</span></div>
              <div class="tiny" style="margin-top:6px">{{ evalResult.comparison.short_stock_route.earliest_ship }}</div>
            </div>
            <div class="alert" :class="evalResult.comparison.whole_bar_route.feasible ? 'good' : 'warn'">
              <div class="t">整根原材路线（父任务已有能力）</div>
              <template v-if="evalResult.comparison.whole_bar_route.best">
                <div class="metric-line"><span>占用完整长材</span><span class="v">{{ evalResult.comparison.whole_bar_route.whole_long_bar_occupied_mm }}mm</span></div>
                <div class="metric-line"><span>切出 3000 后余料</span><span class="v">{{ evalResult.comparison.whole_bar_route.offcut_mm }}mm</span></div>
                <div class="metric-line emphasis"><span>接头 / 固化</span><span class="v">0 / 0 分钟</span></div>
                <div class="tiny" style="margin-top:6px">{{ evalResult.comparison.whole_bar_route.best.tag }}：{{ evalResult.comparison.whole_bar_route.earliest_ship }}</div>
              </template>
              <div v-else class="small">无完整长材，整材路线不可行；只能走拼接。</div>
            </div>
          </div>
          <div class="small muted">{{ evalResult.comparison.conclusion }}</div>

          <div class="divider" style="margin:14px 0" />
          <div v-if="!evalResult.valid" class="alert warn small">
            当前段序/短料组合不可生成工单。请调整段序、换用短料或重新取料后复核。
          </div>
          <template v-else>
            <div class="field" style="margin-bottom:10px">
              <label>
                <input v-model="form.accepted" type="checkbox" style="width:auto;margin-right:6px" />
                客户已确认「有接头的外观」（生成工单前置条件）
              </label>
            </div>
            <div class="grid g2" style="margin-bottom:10px">
              <div class="field">
                <label>客户确认备注</label>
                <input v-model="form.accept_note" type="text" />
              </div>
              <div class="field">
                <label>约定开工时刻（可选，用于逾期释放）</label>
                <input v-model="form.planned_start_at" type="datetime-local" />
              </div>
            </div>
            <div class="row" style="justify-content:flex-end">
              <button class="btn primary" :disabled="!form.accepted || busy === 'create'" @click="createOrder">
                <span v-if="busy === 'create'" class="spinner" />生成拼接工单
              </button>
            </div>
          </template>
        </div>
      </div>

      <!-- --------------------------------------------- 工单列表 -->
      <div class="card" style="margin-bottom:16px">
        <div class="card-head"><h3 class="grow">拼接工单</h3><span class="tag outline">{{ orders.length }}</span></div>
        <div class="card-body tight">
          <div v-if="!orders.length" class="empty small">还没有拼接工单。</div>
          <table v-else>
            <thead><tr><th>工单</th><th>需求</th><th>段序</th><th>接头</th><th>协议</th><th>状态</th><th></th></tr></thead>
            <tbody>
              <tr v-for="o in orders" :key="o.id">
                <td class="mono small">{{ o.code }}</td>
                <td class="small">{{ o.requirement?.code }}</td>
                <td class="small mono">{{ o.segments.map(s => s.tag).join(' + ') }}</td>
                <td class="mono small">{{ (o.joints || []).map(j => j.start_mm + '–' + j.end_mm).join(', ') || '—' }}</td>
                <td class="tiny">{{ o.commitment.policy_label }}</td>
                <td><span class="tag" :class="(SPLICE_STATUS[o.status] || {}).cls">{{ (SPLICE_STATUS[o.status] || {}).label }}</span></td>
                <td style="text-align:right"><button class="btn sm" @click="openOrder(o)">查看 / 操作</button></td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- --------------------------------------------- 工单详情 -->
      <div v-if="activeOrder" class="card">
        <div class="card-head">
          <div class="grow">
            <div class="row tight">
              <h3>{{ activeOrder.code }}</h3>
              <span class="tag" :class="(SPLICE_STATUS[activeOrder.status] || {}).cls">{{ (SPLICE_STATUS[activeOrder.status] || {}).label }}</span>
              <span class="tag outline">{{ activeOrder.commitment.policy_label }}</span>
            </div>
            <div class="tiny muted" style="margin-top:2px">
              {{ activeOrder.requirement?.code }} · {{ activeOrder.requirement?.project }} ·
              成品净长 {{ activeOrder.net_length_mm }}mm · 接头 {{ activeOrder.joint_count }} 个 · 连接件 {{ activeOrder.connector_count }} 个
            </div>
          </div>
          <button class="btn sm ghost" @click="activeOrder = null">收起</button>
        </div>
        <div class="card-body">
          <div class="row" style="gap:8px;margin-bottom:12px">
            <span class="tag" :class="activeOrder.lifecycle.approved ? 'blue' : 'gray'">获批</span>
            <span class="tag" :class="activeOrder.lifecycle.reserved ? 'amber' : 'gray'">预留</span>
            <span class="tag" :class="activeOrder.lifecycle.picked ? 'blue' : 'gray'">已领</span>
            <span class="tag" :class="activeOrder.lifecycle.glued ? 'amber' : 'gray'">胶接</span>
            <span class="tag" :class="activeOrder.lifecycle.inspection_passed ? 'green' : activeOrder.lifecycle.inspection_failed ? 'red' : 'gray'">接头验收</span>
            <span class="tag" :class="activeOrder.lifecycle.shipped ? 'green' : 'gray'">发货</span>
            <span v-if="activeOrder.lifecycle.expired" class="tag gray">逾期释放</span>
          </div>

          <div v-if="activeOrder.status === 'glued'" class="alert warn small" style="margin-bottom:12px">
            <div class="t">固化中 · 还需约 {{ countdown }}</div>
            胶接于 {{ activeOrder.timing.glued_at }}；固化完成于 {{ activeOrder.timing.cure_done_at }}。
            固化未满即抢发货或验收都会被拒绝；固化完成并通过接头验收后才可发货。
            <div v-if="meta?.demo_time_travel" style="margin-top:8px">
              <button class="btn sm" :disabled="busy === 'advance'" @click="act('advance')">演示：推进固化计时到完成</button>
              <span class="tiny muted" style="margin-left:8px">（仅演示开关 CUTPLAN_DEMO_TIME_TRAVEL=1 时可用，规则仍校验）</span>
            </div>
          </div>

          <div v-if="activeOrder.disposition" class="alert small"
               :class="activeOrder.status === 'inspection_failed' ? 'bad' : activeOrder.status === 'expired' ? 'warn' : 'info'"
               style="margin-bottom:12px">
            <span class="t">处置</span>{{ activeOrder.disposition }}
          </div>

          <div class="grid g2" style="align-items:start">
            <div>
              <table style="margin-bottom:12px">
                <thead><tr><th>段序</th><th>短料</th><th>实测/净长</th><th>成品覆盖</th><th>接头</th><th>连接件</th></tr></thead>
                <tbody>
                  <tr v-for="s in activeOrder.segments" :key="s.seq">
                    <td>#{{ s.seq }}</td>
                    <td class="mono small">{{ s.tag }}<div class="tiny muted">{{ s.bar_status }}</div></td>
                    <td class="mono small">{{ s.measured_length_mm }}/{{ s.net_length_mm }}</td>
                    <td class="mono small">{{ s.finished_start_mm }}–{{ s.finished_end_mm }}</td>
                    <td class="mono small">{{ s.joint_start_mm != null ? `${s.joint_start_mm}–${s.joint_end_mm}` : '—' }}</td>
                    <td class="tiny mono">{{ s.connector_serial || '—' }}</td>
                  </tr>
                </tbody>
              </table>
              <div class="small" style="font-weight:650;margin-bottom:6px">物料/连接件占用证据</div>
              <table>
                <thead><tr><th>类型</th><th>物料</th><th>数量</th><th>状态</th><th>预留时间</th></tr></thead>
                <tbody>
                  <tr v-for="a in activeOrder.allocations" :key="a.id">
                    <td class="small">{{ a.kind === 'short_bar' ? '短料' : '连接件' }}</td>
                    <td class="mono small">{{ a.kind === 'short_bar' ? a.bar_tag : a.connector_code }}</td>
                    <td class="mono">{{ a.quantity }}</td>
                    <td><span class="tag" :class="(ALLOC_STATE[a.state] || {}).cls">{{ (ALLOC_STATE[a.state] || {}).label }}</span></td>
                    <td class="tiny muted">{{ a.reserved_at ? new Date(a.reserved_at).toLocaleTimeString('zh-CN') : '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>

            <div>
              <div v-if="activeOrder.whole_bar_source && activeOrder.whole_bar_source.tag" class="alert info small" style="margin-bottom:10px">
                <div class="t">整材路线对照（下单时）</div>
                {{ activeOrder.whole_bar_source.tag }} 切出 3000mm 余 {{ activeOrder.whole_bar_source.offcut_mm }}mm，
                占用完整长材 {{ activeOrder.whole_bar_source.whole_bar_occupied_mm }}mm，无接头、无固化。
              </div>
              <div class="alert good small" style="margin-bottom:10px">
                <div class="t">客户确认</div>
                {{ activeOrder.customer.note || '客户已确认有接头外观' }}
              </div>

              <div class="stack">
                <div v-if="canApprove" class="alert info small">
                  <div class="t">批准方案（{{ activeOrder.commitment.policy_label }}）</div>
                  <template v-if="activeOrder.commitment.policy === 'approval_reserve'">批准后立即一次性预留全部短料与连接件。</template>
                  <template v-else>批准只保存方案不占料，领取时再同时锁定全部材料。</template>
                  <div style="margin-top:8px">
                    <button class="btn primary" :disabled="busy === 'approve'" @click="act('approve')">批准拼接方案</button>
                  </div>
                </div>
                <div v-if="canReserve">
                  <button class="btn primary" :disabled="busy === 'reserve'" @click="act('reserve')">预留全部物料</button>
                </div>
                <div v-if="canPick">
                  <div v-if="activeOrder.commitment.policy === 'allot_on_pick'" class="alert info small" style="margin-bottom:8px">
                    临领时锁定：领取会一次性锁定全部短料与连接件，任一不足则整体失败。
                  </div>
                  <button class="btn primary" :disabled="busy === 'pick'" @click="act('pick')">工装员领取（锁定全部材料）</button>
                </div>
                <div v-if="canGlue">
                  <div class="field" style="margin-bottom:8px">
                    <label>胶接报工单号（幂等键）</label>
                    <input v-model="glueKey" type="text" />
                  </div>
                  <button class="btn good" :disabled="busy === 'glue'" @click="act('glue')">实际胶接报工</button>
                </div>
                <div v-if="canInspect">
                  <div class="alert warn small" style="margin-bottom:8px">固化完成并通过接头验收后才可发货；失败则进入成品处置。</div>
                  <div class="field" style="margin-bottom:8px">
                    <label>接头验收单号（幂等键）</label>
                    <input v-model="inspectKey" type="text" />
                  </div>
                  <div class="field" style="margin-bottom:8px">
                    <label>验收备注</label>
                    <input v-model="inspectNote" type="text" placeholder="如：接头错位 12mm" />
                  </div>
                  <div class="row">
                    <button class="btn good" :disabled="busy === 'inspect'" @click="inspectPassed = true; act('inspect')">验收通过</button>
                    <button class="btn danger" :disabled="busy === 'inspect'" @click="inspectPassed = false; act('inspect')">验收失败</button>
                  </div>
                </div>
                <div v-if="canShip">
                  <button class="btn primary" :disabled="busy === 'ship'" @click="act('ship')">发货</button>
                </div>

                <div v-if="canRevise" style="margin-top:8px;border-top:1px dashed var(--line);padding-top:10px">
                  <div class="small" style="font-weight:650;margin-bottom:6px">重选物料并复核（候选失效后使用）</div>
                  <div class="row" style="gap:6px;margin-bottom:6px">
                    <button v-for="s in shortStock" :key="s.bar_id" class="tag"
                      :class="reviseTags.includes(s.tag) ? 'green' : 'outline'" style="cursor:pointer"
                      :disabled="s.status !== 'available'" @click="toggleRevise(s.tag)">
                      {{ s.tag }} · {{ s.measured_length_mm }}
                    </button>
                  </div>
                  <div class="tiny muted" style="margin-bottom:6px">当前选择：{{ reviseTags.join(' + ') || '未选' }}</div>
                  <button class="btn sm" :disabled="busy === 'revise' || reviseTags.length < 2" @click="revise">复核并更新段序</button>
                </div>

                <div v-if="canExpire || canCancel" style="margin-top:10px;border-top:1px dashed var(--line);padding-top:10px">
                  <div v-if="canExpire" class="field" style="margin-bottom:10px">
                    <label>预留逾期（释放未领部分并通知重排）</label>
                    <button class="btn sm" :disabled="busy === 'expire'" @click="act('expire')">按约定时刻逾期释放</button>
                  </div>
                  <div v-if="canCancel" class="field">
                    <label>撤单原因</label>
                    <input v-model="cancelReason" type="text" />
                    <button class="btn sm danger" style="margin-top:6px" :disabled="busy === 'cancel'" @click="act('cancel')">撤单</button>
                    <div class="tiny muted" style="margin-top:4px">已胶接后撤单只进入成品处置，不把已用短料自动归还为未用库存。</div>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <div v-if="activeOrder.evidence && Object.keys(activeOrder.evidence).length" class="card" style="margin-top:14px;background:#fafbfd">
            <div class="card-head"><h3 class="grow">全链路证据（可回查）</h3></div>
            <div class="card-body">
              <div v-for="(v, k) in activeOrder.evidence" :key="k" class="metric-line">
                <span class="small muted">{{ k }}</span>
                <span class="mono tiny">{{ typeof v === 'object' ? JSON.stringify(v) : v }}</span>
              </div>
              <div v-if="activeOrder.piece_id" class="tiny" style="margin-top:8px;color:var(--good)">
                成品 #{{ activeOrder.piece_id }} 可回查以上全部来源。
              </div>
            </div>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>
