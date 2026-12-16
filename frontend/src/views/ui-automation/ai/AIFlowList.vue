<template>
  <div class="ai-flow-page">
    <div class="page-header">
      <h3>AI 流程编排</h3>
      <p class="subtitle">
        与「AI 用例」并行的新线路：把长链路回归拆成独立的<b>业务函数</b>（Python：<code>ctx.ai_tap</code> /
        <code>ctx.ai_query</code> / <code>ctx.check</code>），用<b>代码控制流转</b>（if / for / try），
        aiTap 用文案或元素库锁定控件、aiQuery 提取状态做值断言。业务函数放仓库
        <code>apps/ui_automation/ai_flows/</code>，平台内/平台外生成共用同一份模板。
      </p>
      <el-alert type="info" :closable="false" show-icon class="entry-tip">
        <template #title>
          v1 试跑入口在开发环境命令行：
          <code>python manage.py run_flow_function &lt;模块.函数&gt; --device &lt;设备&gt; --app-config &lt;应用配置&gt;</code>
          （试跑通过后再提交进仓库；平台内执行与运行记录在后续阶段接入）
        </template>
      </el-alert>
    </div>

    <el-tabs v-model="activeTab">
      <!-- 业务函数库 -->
      <el-tab-pane label="业务函数库" name="functions">
        <div class="toolbar">
          <el-button type="primary" :icon="Refresh" :loading="loadingFlows" @click="loadFlows">刷新</el-button>
          <span class="toolbar-hint">自动发现 <code>ai_flows/</code> 下的 <code>flow_xxx(ctx)</code> 函数</span>
        </div>
        <el-table
          v-loading="loadingFlows"
          :data="flows"
          style="width: 100%"
          empty-text="ai_flows/ 下还没有业务函数（flow_xxx）"
        >
          <el-table-column label="业务函数" min-width="250">
            <template #default="{ row }">
              <code class="func-name">{{ row.name }}</code>
            </template>
          </el-table-column>
          <el-table-column prop="file" label="文件" min-width="220" show-overflow-tooltip />
          <el-table-column label="步骤拆解" min-width="340">
            <template #default="{ row }">
              <div class="doc-cell">{{ row.doc || '-' }}</div>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="100" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" size="small" @click="openCode(row)">查看代码</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <!-- 生成业务函数 -->
      <el-tab-pane label="生成业务函数" name="generate">
        <el-form label-width="96px" class="generate-form">
          <el-form-item label="被测应用">
            <el-input
              v-model="genAppName"
              placeholder="可选，如：万年历（帮助模型理解页面语境）"
              clearable
            />
          </el-form-item>
          <el-form-item label="需求描述" required>
            <el-input
              v-model="genDescription"
              type="textarea"
              :rows="8"
              placeholder="用自然语言描述流程：进入条件 → 每一步操作/等待 → 需要提取的状态和断言。可分条写。"
            />
          </el-form-item>
          <el-form-item>
            <el-button type="primary" :icon="MagicStick" :loading="generating" @click="doGenerate">
              生成业务函数
            </el-button>
            <span class="toolbar-hint" style="margin-left: 12px">
              以共用模板作为 system prompt；只生成草稿不落库，人工确认后放入仓库
            </span>
          </el-form-item>
        </el-form>

        <div v-if="genCode" class="code-result">
          <div class="code-result-head">
            <span>生成结果（可编辑）</span>
            <div>
              <el-button size="small" :icon="CopyDocument" @click="copyText(genCode, '业务函数代码')">
                复制代码
              </el-button>
              <el-button size="small" :icon="MagicStick" :loading="generating" @click="doGenerate">
                重新生成
              </el-button>
            </div>
          </div>
          <el-alert v-if="genWarnings.length" type="warning" :closable="false" style="margin-bottom: 10px">
            <template #title>静态检查提示</template>
            <ul class="warn-list">
              <li v-for="(w, i) in genWarnings" :key="i">{{ w }}</li>
            </ul>
          </el-alert>
          <el-input v-model="genCode" type="textarea" :rows="22" class="code-input" />
          <div class="code-hint">
            确认无误后：复制到 <code>apps/ui_automation/ai_flows/&lt;业务域&gt;.py</code>，
            在 dev 容器用 CLI 对照真机试跑，通过后再提交进仓库（回到「业务函数库」刷新即可见）。
          </div>
        </div>
      </el-tab-pane>

      <!-- 生成模板 -->
      <el-tab-pane label="生成模板" name="template">
        <div class="toolbar">
          <el-button :icon="CopyDocument" @click="copyText(template, '生成模板')">复制模板</el-button>
          <el-button :icon="Refresh" :loading="loadingTemplate" @click="loadTemplate">刷新</el-button>
          <span class="toolbar-hint">
            平台外生成：复制本模板 + 末尾写需求描述发给外部 AI；平台内生成用的是同一份文件
          </span>
        </div>
        <el-input v-model="template" type="textarea" :rows="24" readonly class="code-input" />
        <div class="code-hint">文件位置：<code>{{ templatePath || 'apps/ui_automation/ai_flows/GENERATION_TEMPLATE.md' }}</code></div>
      </el-tab-pane>
    </el-tabs>

    <!-- 查看函数代码 -->
    <el-dialog v-model="codeDialogVisible" :title="codeDialogTitle" width="760px">
      <el-input :model-value="codeDialogText" type="textarea" :rows="20" readonly class="code-input" />
      <template #footer>
        <el-button :icon="CopyDocument" @click="copyText(codeDialogText, '函数代码')">复制</el-button>
        <el-button type="primary" @click="codeDialogVisible = false">关闭</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { ElMessage } from 'element-plus'
import { Refresh, MagicStick, CopyDocument } from '@element-plus/icons-vue'
import {
  getAiFlowFunctions,
  getAiFlowTemplate,
  generateAiFlowFunction
} from '@/api/ui_automation'

const activeTab = ref('functions')

// 业务函数库
const flows = ref([])
const loadingFlows = ref(false)

// 生成模板
const template = ref('')
const templatePath = ref('')
const loadingTemplate = ref(false)

// 平台内生成
const genAppName = ref('')
const genDescription = ref('')
const generating = ref(false)
const genCode = ref('')
const genWarnings = ref([])

// 查看代码弹窗
const codeDialogVisible = ref(false)
const codeDialogTitle = ref('')
const codeDialogText = ref('')

const loadFlows = async () => {
  loadingFlows.value = true
  try {
    const res = await getAiFlowFunctions()
    flows.value = (res.data && res.data.results) || []
  } catch (e) {
    console.error('加载业务函数失败', e)
    ElMessage.error('加载业务函数失败: ' + (e?.response?.data?.error || e?.message || ''))
  } finally {
    loadingFlows.value = false
  }
}

const loadTemplate = async () => {
  loadingTemplate.value = true
  try {
    const res = await getAiFlowTemplate()
    template.value = (res.data && res.data.template) || ''
    templatePath.value = (res.data && res.data.path) || ''
  } catch (e) {
    console.error('加载生成模板失败', e)
    ElMessage.error('加载生成模板失败: ' + (e?.response?.data?.error || e?.message || ''))
  } finally {
    loadingTemplate.value = false
  }
}

const doGenerate = async () => {
  if (!genDescription.value.trim()) {
    ElMessage.warning('请先填写需求描述')
    return
  }
  generating.value = true
  try {
    const res = await generateAiFlowFunction({
      description: genDescription.value.trim(),
      app_name: genAppName.value.trim()
    })
    const data = res.data || {}
    genCode.value = data.code || ''
    genWarnings.value = data.warnings || []
    if (!genCode.value) {
      ElMessage.warning('模型没有返回可用代码，请重试')
    } else {
      ElMessage.success(data.message || '已生成业务函数草稿（未落库）')
    }
  } catch (e) {
    console.error('生成业务函数失败', e)
    const msg = e?.response?.data?.error || e?.response?.data?.message || e?.message || '生成失败'
    ElMessage.error('生成失败: ' + msg)
  } finally {
    generating.value = false
  }
}

const openCode = (row) => {
  codeDialogTitle.value = `业务函数 · ${row.name}`
  codeDialogText.value = row.code || ''
  codeDialogVisible.value = true
}

const copyText = async (text, label) => {
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success(`已复制${label}`)
  } catch (e) {
    ElMessage.error('复制失败，请手动选择文本复制')
  }
}

onMounted(() => {
  loadFlows()
  loadTemplate()
})
</script>

<style scoped lang="scss">
.ai-flow-page {
  padding: 20px;

  .page-header {
    margin-bottom: 12px;

    h3 {
      margin: 0 0 6px;
      font-size: 22px;
      font-weight: 600;
      color: #303133;
    }

    .subtitle {
      margin: 0 0 12px;
      color: #606266;
      font-size: 14px;
      line-height: 1.8;

      code {
        background: #f4f4f5;
        padding: 1px 5px;
        border-radius: 3px;
        font-size: 13px;
        color: #c7254e;
      }
    }

    .entry-tip {
      :deep(.el-alert__title) {
        font-size: 13px;
        line-height: 1.8;
      }

      code {
        background: #f4f4f5;
        padding: 1px 5px;
        border-radius: 3px;
        font-size: 13px;
        color: #c7254e;
      }
    }
  }

  :deep(.el-tabs__item) {
    font-size: 14px;
  }

  .toolbar {
    display: flex;
    gap: 10px;
    align-items: center;
    margin-bottom: 12px;
    flex-wrap: wrap;
  }

  .toolbar-hint {
    color: #606266;
    font-size: 13px;
    line-height: 1.7;

    code {
      background: #f4f4f5;
      padding: 1px 5px;
      border-radius: 3px;
      font-size: 13px;
      color: #c7254e;
    }
  }

  .func-name {
    color: #409eff;
    font-size: 14px;
    font-weight: 600;
  }

  .doc-cell {
    white-space: pre-wrap;
    font-size: 13px;
    line-height: 1.75;
    color: #303133;
    max-height: 140px;
    overflow: auto;
  }

  .generate-form {
    max-width: 920px;
  }

  .code-result {
    margin-top: 8px;

    .code-result-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 8px;
      font-size: 14px;
      color: #303133;
      font-weight: 600;
    }
  }

  .code-input :deep(.el-textarea__inner) {
    font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, 'Courier New', monospace;
    font-size: 14px;
    line-height: 1.75;
    color: #1f2328;
    letter-spacing: 0.2px;
    font-variant-ligatures: none;
  }

  .code-hint {
    margin-top: 8px;
    color: #606266;
    font-size: 13px;
    line-height: 1.7;

    code {
      background: #f4f4f5;
      padding: 1px 5px;
      border-radius: 3px;
      font-size: 13px;
      color: #c7254e;
    }
  }

  .warn-list {
    margin: 0;
    padding-left: 18px;
    font-size: 13px;
    line-height: 1.8;
    color: #606266;
  }
}
</style>
