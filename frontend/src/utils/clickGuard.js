/**
 * 全局按钮防重复点击（2026-12-04）
 *
 * 为什么做成全局而不是逐个按钮加：
 * 全站 90+ 个页面、800+ 个 el-button，逐个加 :loading / 加锁既不现实，也一定会漏。
 * 这里在 document 的 **捕获阶段** 拦一次 click，命中要拦的按钮就直接 stopPropagation，
 * 事件到不了按钮，业务 handler 根本不会执行 —— 也就不会重复发请求/重复弹窗。
 *
 * 两条拦截规则：
 *  ① ev.detail > 1 —— 浏览器的"连击计数"。系统双击间隔（约 500ms）内的第 2、3 次点击
 *     会被判定为同一次连击而丢弃，这是"手抖双击"最准确的判据。
 *  ② 同一元素在 guardMs（默认 300ms）内再次被点 —— 兜住少数 detail 不递增的情况。
 * 于是：手速狂点会合并成一次；正常节奏的连续操作（如连续点「添加一行」）不受影响。
 *
 * 不拦的：不同按钮、输入框数字步进、分页、日期面板、下拉选项、单选/复选组
 * （这些控件的"连点"是正常操作）。真正的双击事件（dblclick）在本项目里没有使用，
 * 因此丢掉第 2 次 click 不会破坏任何交互。
 *
 * 按钮之外还有一层兜底：写请求（POST/PUT/PATCH/DELETE）在 utils/api.js 里做了
 * "同接口同参数在途去重"，即使两次点击间隔超过上面的时间窗，也不会重复提交。
 *
 * 用法：
 *   installClickGuard(app)                      // main.js 里装一次，全站生效
 *   <el-button v-reclick-guard>…                // 可选：显式声明（默认 300ms）
 *   <el-button v-reclick-guard="1500">…         // 可选：自定义时间窗（重要提交按钮）
 *   <el-button v-reclick-guard="{ off: true }">…// 可选：显式放行
 *   <el-button data-guard="off">…               // 可选：不写指令也能放行
 *   <el-button data-guard-ms="2000">…           // 可选：不写指令也能改时间窗
 */

export const DEFAULT_GUARD_MS = 300

// 命中这些容器内部的点击不做拦截（这些控件的连点是正常操作）
const SKIP_CONTAINER_SELECTOR = [
  '.el-input-number',
  '.el-pagination',
  '.el-picker-panel',
  '.el-date-picker',
  '.el-select-dropdown',
  '.el-slider',
  '.el-tabs__nav',
  '.el-carousel',
  '.el-checkbox-group',
  '.el-radio-group',
].join(',')

// 只拦"动作类"元素：按钮、菜单命令、链接按钮
const GUARDED_SELECTOR = [
  'button',
  'a.el-link',
  'li.el-dropdown-menu__item',
].join(',')

const lastClickAt = new WeakMap()
let installed = false

function resolveTarget(ev) {
  const node = ev.target
  if (!node || node.nodeType !== 1) return null
  const el = node.closest(GUARDED_SELECTOR)
  if (!el) return null
  // 连点属正常操作的控件一律跳过
  if (el.closest(SKIP_CONTAINER_SELECTOR)) return null
  if (el.disabled) return null
  if (el.getAttribute('aria-disabled') === 'true') return null
  // 显式放行
  if (el.dataset && el.dataset.guard === 'off') return null
  if (el.closest('[data-guard="off"]')) return null
  return el
}

function guardWindow(el) {
  const raw = el.dataset && el.dataset.guardMs
  const ms = Number(raw)
  return Number.isFinite(ms) && ms > 0 ? ms : DEFAULT_GUARD_MS
}

function onClickCapture(ev) {
  const el = resolveTarget(ev)
  if (!el) return
  const now = Date.now()
  // ① 同一次连击（detail 递增）= 手抖双击，直接丢弃
  const isRepeatOfSameBurst = Number(ev.detail) > 1
  // ② 同一元素在时间窗内被再次点击
  const last = lastClickAt.get(el) || 0
  const isTooSoon = now - last < guardWindow(el)
  if (isRepeatOfSameBurst || isTooSoon) {
    // 捕获阶段掐断：既不触发按钮自身的 click，也不会冒泡到任何 @click
    ev.stopPropagation()
    ev.preventDefault()
    return
  }
  lastClickAt.set(el, now)
}

/** v-reclick-guard / v-reclick-guard="1500" / v-reclick-guard="{ ms: 1500 }" / { off: true } */
export const reclickGuardDirective = {
  mounted(el, binding) {
    const v = binding.value
    if (v === false || (v && v.off)) {
      el.dataset.guard = 'off'
      return
    }
    const ms = typeof v === 'number' ? v : (v && typeof v.ms === 'number' ? v.ms : 0)
    if (ms > 0) el.dataset.guardMs = String(ms)
  },
}

/** 安装全局防重复点击（幂等，重复调用不会重复绑定） */
export function installClickGuard(app) {
  if (app) app.directive('reclick-guard', reclickGuardDirective)
  if (installed || typeof document === 'undefined') return
  document.addEventListener('click', onClickCapture, true)
  installed = true
}

export default installClickGuard
