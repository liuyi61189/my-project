<template>
  <div class="canvas-board">
    <div class="page-header">
      <div class="header-left">
        <el-button size="small" plain @click="goBack">← 返回任务列表</el-button>
        <h2>📂 画布任务看板</h2>
      </div>
      <div class="header-right">
        <span v-if="proto" class="proto-title">{{ proto.title || ('原型 #' + protoId) }}</span>
        <el-button size="small" type="primary" plain @click="goToPipeline">📊 主流水线</el-button>
        <el-button size="small" type="success" plain @click="goToCaseMerge">🧪 用例集合</el-button>
        <el-button size="small" type="info" plain @click="startCompare"
          :loading="compareBusy" :disabled="compareLocked || !compareTargetCount"
          :title="compareHint">
          {{ compareBusy ? '⏳ 比对中…' : ('🔄 比对替换选中画布' + (compareTargetCount ? ` (${compareTargetCount})` : '')) }}
        </el-button>
        <el-button size="small" type="danger" plain @click="deleteSelectedPages"
          :loading="deletingPages"
          :disabled="deletingPages || compareLocked || !compareTargetCount"
          :title="`删除勾选的 ${compareTargetCount} 张画布（不可逆；文件夹筛选只影响查看，不影响删除范围）`">
          🗑 删除选中画布{{ compareTargetCount ? ` (${compareTargetCount})` : '' }}
        </el-button>
        <el-button size="small" @click="loadDetail" :loading="loading">刷新</el-button>
      </div>
    </div>

    <!-- 任务级全量运行中：全量会遍历所有画布，此时单画布提交会被后端 409 拒绝 -->
    <el-alert v-if="protoRunning" type="warning" :closable="false" show-icon class="proto-running-alert"
      :title="`该任务正在全量生成中（已运行 ${fmtElapsed(protoRunning.elapsed_sec)}）`"
      description="全量运行已经覆盖所有画布，此时单独提交某个画布会被拒绝（同一批画布重复处理只会白白消耗模型额度）。请等全量结束后再补跑；若确认线程已中断，可在提交时选择「强制重跑」。" />

    <el-tabs v-model="activeTab" class="board-tabs">
      <!-- ============ Tab1：画布任务看板（按画布独立分支） ============ -->
      <el-tab-pane label="画布任务看板" name="board">
        <!-- 文件夹筛选与全局控制条 -->
        <div class="folder-filter-bar" v-if="folderGroups.length">
          <div class="filter-controls">
            <el-select v-model="folderFilter" placeholder="按文件夹筛选" clearable size="small" style="width: 220px">
              <el-option label="全部文件夹" value="" />
              <el-option v-for="fg in folderGroups" :key="fg.path" :label="fg.path || '未分组'" :value="fg.path" />
            </el-select>
            <el-checkbox
              v-model="globalAllSelected"
              :indeterminate="globalIndeterminate"
              @change="onGlobalSelectAllChange"
              style="margin-left: 8px"
            >
              全选当前画布
            </el-checkbox>
            <el-button
              v-if="totalSelectedCount > 0"
              size="small"
              plain
              @click="onGlobalSelectAll(false)"
              style="margin-left: 8px"
            >
              清空勾选
            </el-button>
          </div>
          <span class="folder-count">
            已勾选 <b style="color: #409EFF">{{ totalSelectedCount }}</b> / 共 {{ filteredPages.length }} 个画布 ({{ folderGroups.length }} 个文件夹)
          </span>
        </div>

        <div v-if="!pages.length" class="empty-tip">
          <el-empty description="尚无画布数据，请先在主流程运行读取阶段" />
        </div>
        <div v-else class="folder-groups">
          <div v-for="fg in filteredFolderGroups" :key="fg.path || '__ungrouped__'" class="folder-group">
            <div class="folder-header">
              <div class="folder-title">
                <el-checkbox v-model="fg.allSelected" @change="onFolderSelectAll(fg)" :indeterminate="fg.indeterminate">
                  {{ fg.path || '未分组' }} ({{ fg.pages.length }})
                </el-checkbox>
              </div>
              <!-- 批量按钮的语义：作用于「本文件夹下被勾选的画布」。
                   一个都没勾时按钮整体隐藏（而不是置灰）：置灰的彩色按钮仍会被
                   误读成"点这一块＝执行这一块"，而实际执行范围取决于勾选，
                   隐藏能让"要执行就先勾画布"这件事变得没有歧义。
                   按钮上的数字就是本次会执行的画布数量，动手前即可核对。 -->
              <div class="folder-actions" v-if="fg.selectedCount">
                <span class="action-scope">将对勾选的 {{ fg.selectedCount }} 个画布执行：</span>
                <el-button size="mini" type="info" plain @click="onFolderBatchAction(fg, 'struct')">
                  🔧 结构化 ({{ fg.selectedCount }})
                </el-button>
                <el-button size="mini" type="primary" @click="onFolderBatchAction(fg, 'clarify')">
                  🔍 澄清 ({{ fg.selectedCount }})
                </el-button>
                <el-button size="mini" type="success" @click="onFolderBatchAction(fg, 'design')">
                  📐 测试设计 ({{ fg.selectedCount }})
                </el-button>
                <el-button size="mini" type="warning" @click="onFolderBatchAction(fg, 'generate-cases')">
                  📋 用例 ({{ fg.selectedCount }})
                </el-button>
              </div>
              <div class="folder-actions folder-actions--hint" v-else>
                <span class="action-scope action-scope--muted">勾选画布后可批量执行（当前未勾选）</span>
              </div>
            </div>
            <div class="canvas-grid">
              <el-card v-for="p in fg.pages" :key="p.id" class="canvas-card" shadow="hover"
                :class="{ 'is-failed': p.stage_status === 'failed', 'is-active': p.stage_status === 'extracting', 'is-selected': p.selected }">
                <el-image v-if="p.screenshot" class="card-thumb" :src="shotUrl(p.screenshot)"
                  :preview-src-list="shotPreviewList(p)" :initial-index="0" fit="contain" hide-on-click-modal lazy>
                  <template #error><div class="thumb-error">截图加载失败</div></template>
                </el-image>
                <div class="card-thumb thumb-empty" v-else>
                  <span>暂无截图</span>
                </div>
                <div class="card-head">
                  <div class="card-title">
                    <el-checkbox v-model="p.selected" @change="onCanvasSelect(p, fg)" style="margin-right: 8px" />
                    <span class="page-no">P{{ p.page_no }}</span>
                    <span class="page-name">{{ p.page_name || '未命名画布' }}</span>
                  </div>
                  <el-tag v-if="runningMap[p.id] !== undefined" type="warning" size="small" effect="dark">
                    ⏳ 生成中 {{ fmtElapsed(runningMap[p.id]) }}
                  </el-tag>
                  <el-tag :type="stageMeta(p.current_stage, p.stage_status).type" size="small">
                    {{ stageMeta(p.current_stage, p.stage_status).label }}
                  </el-tag>
                </div>
                <el-progress class="card-progress" :percentage="Math.round(p.current_stage / 4 * 100)"
                  :status="p.stage_status === 'failed' ? 'exception' : ''" :stroke-width="8" />
                <div class="card-meta">
                  <span>识别摘要：{{ p.recognition_note || '无' }}</span>
                </div>
                <div v-if="p.error_message && p.stage_status === 'failed'" class="card-error">⚠ {{ p.error_message }}</div>
                <div class="card-actions">
                  <el-button type="primary" size="small" @click="openCanvas(p)">进入当前阶段</el-button>
                  <el-button size="small" @click="openCanvas(p)">查看产物</el-button>
                </div>
              </el-card>
            </div>
          </div>
        </div>
      </el-tab-pane>

      <!-- ============ Tab2：跨画布用例集合 ============ -->
      <el-tab-pane label="用例集合" name="cases" lazy>
        <div class="cases-toolbar">
          <el-select v-model="caseFilter" placeholder="按画布筛选" clearable size="small" style="width: 260px">
            <el-option label="全部画布" value="all" />
            <el-option v-for="p in pages" :key="p.id" :label="(p.parent_name ? (p.parent_name + ' / ') : '') + (p.page_name || ('P' + p.page_no))"
              :value="p.id" />
          </el-select>
          <span class="cases-count">共 {{ filteredCases.length }} 条正式用例 / {{ filteredSmoke.length }} 条冒烟</span>
        </div>

        <el-empty v-if="!filteredCases.length && !filteredSmoke.length" description="尚无任何用例产物" />
        <div v-else class="cases-wrap">
          <el-collapse v-model="caseGroups" accordion>
            <el-collapse-item v-for="grp in groupedCases" :key="grp.key" :name="grp.key" :title="grp.title">
              <el-table :data="grp.items" size="small" border stripe max-height="520">
                <el-table-column type="index" width="48" />
                <el-table-column prop="module" label="模块" width="160" />
                <el-table-column label="用例标题" min-width="220">
                  <template #default="{ row }">{{ row.title || '未命名用例' }}</template>
                </el-table-column>
                <el-table-column prop="precondition" label="前置条件" min-width="160" show-overflow-tooltip />
                <el-table-column label="步骤数" width="90" align="center">
                  <template #default="{ row }">{{ row.steps || 0 }}</template>
                </el-table-column>
                <el-table-column label="来源画布" width="180" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.sourceCanvas }}</template>
                </el-table-column>
              </el-table>
            </el-collapse-item>
          </el-collapse>

          <div v-if="filteredSmoke.length" class="smoke-block">
            <h4>冒烟用例
              <el-button size="small" type="success" plain style="margin-left: 12px"
                :loading="exportingSmoke" @click="exportSmokeZentao"
                title="导出为禅道可导入的 xlsx：整份冒烟压成 1 条用例，用例标题=文件名，步骤与预期按行一一对应">
                📤 导出到禅道
              </el-button>
            </h4>
            <el-table :data="filteredSmoke" size="small" border stripe max-height="360">
              <el-table-column type="index" width="48" />
              <el-table-column prop="module" label="模块" width="160" />
              <el-table-column label="用例标题" min-width="240">
                <template #default="{ row }">{{ row.title || '未命名用例' }}</template>
              </el-table-column>
              <el-table-column label="来源画布" width="200" show-overflow-tooltip>
                <template #default="{ row }">{{ row.sourceCanvas }}</template>
              </el-table-column>
            </el-table>
          </div>
        </div>
      </el-tab-pane>
    </el-tabs>

    <!-- ============ 单画布详情抽屉 ============ -->
    <el-drawer :title="focused && ((focused.parent_name ? (focused.parent_name + ' / ') : '') + 'P' + focused.page_no + ' ' + (focused.page_name || '未命名画布')) + ' · 单画布流水线'"
      v-model="drawerVisible" size="62%" direction="rtl" @closed="focused = null">
      <div v-if="focused" class="canvas-detail" v-loading="_fullLoading" element-loading-text="正在加载画布详细产物...">
        <el-alert type="info" :closable="false" show-icon
          :title="`当前阶段：${stageMeta(focused.current_stage, focused.stage_status).label}`"
          :description="`单画布模式：每点击一次下方按钮只会对「P${focused.page_no} ${focused.page_name || '未命名画布'}」这一个画布生效，不影响其他画布（原型允许同名画布，以 P 页码区分）。`" />

        <el-alert v-if="focused && runningMap[focused.id] !== undefined" type="warning" :closable="false" show-icon
          :title="`该画布正在生成中（已运行 ${fmtElapsed(runningMap[focused.id])}）`"
          description="重复提交不会加快进度，只会让同一画布并行跑多份、重复消耗模型额度并互相覆盖产物。请等待完成；若确认线程已中断（如容器重启），可在提交时选择「强制重跑」。" />

        <div class="detail-actions">
          <el-button size="small" :loading="busy" @click="runCanvasStage('struct', focused)">🔧 结构化</el-button>
          <el-button size="small" :loading="busy" @click="runCanvasStage('clarify', focused)">🔍 澄清</el-button>
          <el-button size="small" :loading="busy" @click="runCanvasStage('design', focused)">📐 测试设计</el-button>
          <el-button size="small" type="primary" :loading="busy" @click="runCanvasStage('generate-cases', focused)">📋 生成用例</el-button>
        </div>

        <el-steps :active="focused.current_stage" align-center finish-status="success" class="detail-steps">
          <el-step title="读取" />
          <el-step title="通读" />
          <el-step title="澄清/设计" />
          <el-step title="用例" />
        </el-steps>

        <div v-if="focused.screenshot || (focused.screenshot_segments && parseArr(focused.screenshot_segments).length)" class="detail-shot">
          <h5>📷 画布截图</h5>
          <el-image
            :src="shotUrl(focused.screenshot)"
            :preview-src-list="shotPreviewList(focused)"
            fit="contain"
            style="width: 100%; max-height: 320px; background: #f5f7fa; border-radius: 6px;"
            :initial-index="0"
            hide-on-click-modal
          />
          <div v-if="parseArr(focused.screenshot_segments).length > 1" class="shot-segs">
            <span>该画布被拆分为 {{ parseArr(focused.screenshot_segments).length }} 段，点击图片可逐段查看</span>
          </div>
        </div>

        <!-- 画布级产物：查看 / 编辑（保存后自动重算任务级合并视图） -->
        <CanvasArtifactCard title="需求摘要与模块拆分" icon="📄" kind="text"
          field="page_summary" :raw="focused.page_summary"
          :proto-id="protoId" :page-id="focused.id"
          :class="{ 'stage-current': focused.current_stage === 1 }"
          @saved="onArtifactSaved" />

        <CanvasArtifactCard title="需求澄清" icon="❓" kind="clarify"
          field="page_clarification" :raw="focused.page_clarification"
          :proto-id="protoId" :page-id="focused.id"
          :class="{ 'stage-current': focused.current_stage === 2 }"
          @saved="onArtifactSaved" />

        <CanvasArtifactCard title="测试点" icon="🧩" kind="json"
          field="page_testpoints_json" :raw="focused.page_testpoints_json"
          :proto-id="protoId" :page-id="focused.id"
          :class="{ 'stage-current': focused.current_stage === 3 }"
          @saved="onArtifactSaved" />

        <CanvasArtifactCard title="正式用例" icon="🧪" kind="json"
          field="page_testcases_json" :raw="focused.page_testcases_json"
          :proto-id="protoId" :page-id="focused.id"
          :class="{ 'stage-current': focused.current_stage === 3 }"
          @saved="onArtifactSaved" />

        <CanvasArtifactCard title="冒烟用例" icon="🔥" kind="json"
          field="page_smoke_json" :raw="focused.page_smoke_json"
          :proto-id="protoId" :page-id="focused.id"
          :class="{ 'stage-current': focused.current_stage === 4 }"
          @saved="onArtifactSaved" />
      </div>
    </el-drawer>

    <!-- 画布局部比对：差异弹窗人工确认后才允许替换（不写库的一步在后端） -->
    <el-dialog v-model="compareDialogVisible" title="🔄 比对结果 · 确认要同步的画布"
      width="1120px" top="5vh" :close-on-click-modal="false">
      <el-alert type="info" :closable="false" show-icon style="margin-bottom: 10px"
        title="比对基于当前需求链接重新读取（零模型调用），仅分析勾选的画布；确认后才会写库"
        :description="`共比对 ${compareItems.length} 张画布：有变化 ${compareChangedCount} 张、${compareReadIncomplete ? `读取不完整无法判定是否已删除 ${compareMissingUncertainCount} 张` : `原型中已不存在 ${compareMissingItems.length} 张`}、原型新增 ${compareAdditions.length} 张；本次读取到 ${compareNewCount} 页 / 库中 ${compareDbCount} 页。三类差异可分别勾选后一次同步（替换 / 删除 / 新增），其余画布与其它产物按对应规则处理。`" />
      <el-alert v-if="compareReadIncomplete" type="error" :closable="false" show-icon
        style="margin-bottom: 10px" title="本次读取不完整，无法判定画布是否被删除（「待删除」已隐藏）"
        description="只读到很少的页面，通常是链接需要登录/cookie、网络异常或页面树未展开。为避免误删，后端已取消「画布已不存在」的判定；请先修复读取后重新比对。" />
      <el-alert v-if="compareUnreliable" type="error" :closable="false" show-icon
        style="margin-bottom: 10px" title="本次读取可能不完整，差异判定仅供参考"
        description="检测到原型 SPA 渲染异常 / 读取页数少于库中记录 / 重复截图告警：新截图可能不是真实画布内容，「有变化」可能是假阳性。因此下方默认不勾选任何画布，请逐张核对新旧截图预览，确认无误后再手动勾选替换；必要时先配置任务级 Cookie 再重新比对。" />
      <el-alert v-if="compareWarnings.length" type="warning" :closable="false" show-icon
        style="margin-bottom: 10px" title="比对提示">
        <template #default>
          <div v-for="(w, i) in compareWarnings" :key="i" style="line-height: 1.6">· {{ w }}</div>
        </template>
      </el-alert>
      <div class="cmp-section-title">① 内容有变化 → 替换</div>
      <el-table :data="compareReplaceItems" size="small" border max-height="360">
        <el-table-column width="50" align="center">
          <template #default="{ row }">
            <el-checkbox v-model="row._checked"
              :disabled="!row.changed || (row.matched_by === 'ambiguous' && !row._chosen)" />
          </template>
        </el-table-column>
        <el-table-column label="画布" width="190">
          <template #default="{ row }">
            <div style="font-weight: 600">P{{ row.page_no }} {{ row.page_name || '未命名' }}</div>
            <div v-if="row.name_changed && row.new_page_name"
              style="font-size: 11px; color: #E6A23C; margin-top: 2px">
              新名：{{ row.new_page_name }}（内容相似 {{ row.content_sim }}）
            </div>
            <div style="font-size: 11px; color: #909399; margin-top: 3px">对齐：{{ matchedLabel(row.matched_by) }}</div>
          </template>
        </el-table-column>
        <el-table-column label="判定" width="150">
          <template #default="{ row }">
            <el-tag v-if="row.changed" type="danger" size="small" effect="dark">有变化</el-tag>
            <el-tag v-else type="info" size="small">无变化</el-tag>
            <el-tag v-if="row.name_changed" type="warning" size="small"
              style="margin-left: 4px">改名</el-tag>
            <div style="font-size: 11px; color: #909399; margin-top: 4px">
              截图{{ row.shot_changed === true ? '变' : row.shot_changed === false ? '未变' : '未知' }} ·
              文本{{ row.text_changed ? '变' : '未变' }}
            </div>
            <div style="font-size: 11px; color: #909399">依据 {{ basisLabel(row.basis) }}</div>
          </template>
        </el-table-column>
        <el-table-column label="旧图 / 新图" width="240">
          <template #default="{ row }">
            <div style="display: flex; gap: 8px; align-items: flex-start">
              <div style="flex: 1; text-align: center">
                <div style="font-size: 11px; color: #909399">旧</div>
                <el-image v-if="row.old_screenshot" :src="shotUrl(row.old_screenshot)"
                  :preview-src-list="[shotUrl(row.old_screenshot)]" fit="contain"
                  style="width: 100%; height: 88px; border: 1px solid #EBEEF5; border-radius: 4px" />
                <span v-else style="font-size: 11px; color: #C0C4CC">无截图</span>
              </div>
              <div style="flex: 1; text-align: center">
                <div style="font-size: 11px; color: #909399">新</div>
                <el-image v-if="row.new_screenshot" :src="shotUrl(row.new_screenshot)"
                  :preview-src-list="[shotUrl(row.new_screenshot)]" fit="contain"
                  style="width: 100%; height: 88px; border: 1px solid #EBEEF5; border-radius: 4px" />
                <span v-else style="font-size: 11px; color: #C0C4CC">无截图</span>
              </div>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="说明 / 手动映射" min-width="220">
          <template #default="{ row }">
            <div style="font-size: 12px; line-height: 1.5">{{ row.reason }}</div>
            <div v-if="row.matched_by === 'ambiguous'" style="margin-top: 6px">
              <el-select v-model="row._chosen" size="small" placeholder="选择对应的新画布" style="width: 100%">
                <el-option v-for="c in row.candidates" :key="c.page_no"
                  :label="`P${c.page_no} ${c.page_name}`" :value="c.page_no" />
              </el-select>
            </div>
            <div v-if="row.old_text_len || row.new_text_len"
              style="font-size: 11px; color: #909399; margin-top: 4px">
              文本长度 {{ row.old_text_len }} → {{ row.new_text_len }}
            </div>
          </template>
        </el-table-column>
      </el-table>
      <div v-if="compareReadIncomplete && compareMissingUncertainCount" class="cmp-uncertain-tip">
        ⓘ 另有 {{ compareMissingUncertainCount }} 张画布在本次读取中未匹配到，但读取不完整，
        不能据此判定已被删除，因此未列入「待删除」。
      </div>

      <div v-if="!compareReadIncomplete && compareMissingItems.length" class="cmp-section-title">
        ② 原型中已不存在 → 删除画布（不可逆：连带清理该画布全部产物）
      </div>
      <el-table v-if="!compareReadIncomplete && compareMissingItems.length"
        :data="compareMissingItems" size="small" border max-height="260">
        <el-table-column width="50" align="center">
          <template #default="{ row }"><el-checkbox v-model="row._checked" /></template>
        </el-table-column>
        <el-table-column label="画布" width="200">
          <template #default="{ row }">
            <div style="font-weight: 600">P{{ row.page_no }} {{ row.page_name || '未命名' }}</div>
            <div style="font-size: 11px; color: #909399; margin-top: 3px">对齐：{{ matchedLabel(row.matched_by) }}</div>
          </template>
        </el-table-column>
        <el-table-column label="库中旧图" width="130">
          <template #default="{ row }">
            <el-image v-if="row.old_screenshot" :src="shotUrl(row.old_screenshot)"
              :preview-src-list="[shotUrl(row.old_screenshot)]" fit="contain"
              style="width: 100%; height: 72px; border: 1px solid #EBEEF5; border-radius: 4px" />
            <span v-else style="font-size: 11px; color: #C0C4CC">无截图</span>
          </template>
        </el-table-column>
        <el-table-column label="说明" min-width="260">
          <template #default="{ row }">
            <div style="font-size: 12px; line-height: 1.5">{{ row.reason }}</div>
            <div style="font-size: 11px; color: #909399; margin-top: 4px">
              勾选后按「删除画布」处理：该画布的行、逐页产物、结构化需求、摘要段落、
              测试点/用例/冒烟里的旧条目都会被清理。
            </div>
          </template>
        </el-table-column>
      </el-table>

      <div v-if="compareAdditions.length" class="cmp-section-title">
        ③ 原型中新出现 → 新增画布（只建空行，产物需你后续重跑）
      </div>
      <el-table v-if="compareAdditions.length" :data="compareAdditions" size="small"
        border max-height="260">
        <el-table-column width="50" align="center">
          <template #default="{ row }"><el-checkbox v-model="row._checked" /></template>
        </el-table-column>
        <el-table-column label="新画布" width="200">
          <template #default="{ row }">
            <div style="font-weight: 600">P{{ row.page_no }} {{ row.page_name || '未命名' }}</div>
            <div style="font-size: 11px; color: #909399; margin-top: 3px">{{ row.folder || '未分组' }}</div>
          </template>
        </el-table-column>
        <el-table-column label="新图" width="130">
          <template #default="{ row }">
            <el-image v-if="row.screenshot" :src="shotUrl(row.screenshot)"
              :preview-src-list="[shotUrl(row.screenshot)]" fit="contain"
              style="width: 100%; height: 72px; border: 1px solid #EBEEF5; border-radius: 4px" />
            <span v-else style="font-size: 11px; color: #C0C4CC">无截图</span>
          </template>
        </el-table-column>
        <el-table-column label="说明" min-width="260">
          <template #default="{ row }">
            <div style="font-size: 12px; line-height: 1.5">
              库里没有这张画布（页号与名称都不冲突），勾选后新增一行并纳入后续流程。
            </div>
            <div style="font-size: 11px; color: #909399; margin-top: 4px">
              文本长度 {{ row.text_len }}；新增画布默认不生成任何产物，需你运行结构化 → 澄清 → 测试点 → 用例。
            </div>
          </template>
        </el-table-column>
      </el-table>

      <template #footer>
        <span style="float: left; font-size: 12px; color: #909399; line-height: 32px">
          已选
          <b style="color: #409EFF">{{ compareReplacePicked.length }}</b> 替换 ·
          <b style="color: #F56C6C">{{ compareMissingPicked.length }}</b> 删除 ·
          <b style="color: #67C23A">{{ compareAddPicked.length }}</b> 新增
        </span>
        <el-button size="small" @click="compareDialogVisible = false">取消</el-button>
        <el-button size="small" type="danger" :loading="compareSyncing"
          :disabled="!compareSyncTotal || compareSyncing" @click="confirmCompareSync">
          同步选中的 {{ compareSyncTotal }} 张画布
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script>
import request from '@/utils/api'
import CanvasArtifactCard from './CanvasArtifactCard.vue'

export default {
  name: 'ModaoCanvasBoard',
  components: { CanvasArtifactCard },
  data() {
    return {
      protoId: this.$route.params.id,
      proto: null,
      pages: [],
      activeTab: 'board',
      loading: false,
      busy: false,
      drawerVisible: false,
      focused: null,
      caseFilter: 'all',
      caseGroups: '',
      pollTimer: null,
      // 轮询世代号：stopPoll 递增后，任何在途 tick 都不会再排下一次
      pollGen: 0,
      folderFilter: '',
      // 待写回服务端的勾选变更 {pageId: bool}；合并成一次请求。
      // 同时用于 loadDetail 时"不被轮询覆盖"，见 loadDetail 里的注释。
      pendingSelection: {},
      _selTimer: null,
      // 首屏走 ?light=1 轻量接口；这两个标记控制"是否已补拉过全量详情"，
      // 一旦补拉过，后续轮询也必须用全量，避免把抽屉/用例集合刚拿到的大字段清掉。
      _fullLoaded: false,
      _fullLoading: false,
      _polling: false,
      pollFailCount: 0,
      // 正在运行的画布（后端进程内锁快照 [{page_id, action, elapsed_sec}]）。
      // 用途：① 画布卡片显示「生成中 已 X 分」；② runCanvasStage 提交前拦截重复提交。
      // 背景：proto 100（2026-11-13）同一画布被 4~7 条线程并行跑，2/3 的模型调用是重复的。
      runningPages: [],
      // 任务级（全量/选中联合）运行中：此时单画布提交会被后端 409 拒绝（全量已覆盖该画布）
      protoRunning: null,
      // 画布局部比对 / 替换：比对是纯读（后端异步），差异弹窗人工确认后才写库
      compareBusy: false,
      compareId: '',
      compareDialogVisible: false,
      compareItems: [],
      // 比对三类差异：items（含 changed/missing）+ additions（原型新增）
      compareAdditions: [],
      compareWarnings: [],
      compareReplacing: false,
      compareTimer: null,
      _compareStartAt: 0,
      // —— 防重入锁（2026-12-03）——
      // 比对是「确认框 → POST → 2s 轮询」的长流程，连点会叠出多个确认框、
      // 重复提交多个比对任务、并叠加多条轮询循环，页面直接卡死。
      // _compareSubmitting：确认框打开到 POST 返回之间的窗口（此时 compareBusy 还是 false）
      // _compareLockAt：加锁时间，用于 30 秒无进展时自愈，避免异常残留把按钮永久锁死
      _compareSubmitting: false,
      _compareLockAt: 0,
      _comparePollGen: 0,
      // 上一次轮询因超时结束 → 下次点击带 force 强制重开，避免被后端死任务"接管"
      _compareForceNext: false,
      // 同步（替换/删除/新增）确认后的提交锁，防止确认框阶段连点导致重复写库
      _compareSyncSubmitting: false,
      // 读取可靠性：链接需登录/cookie 时 SPA 可能不渲染，截图差异是假阳性
      compareUnreliable: false,
      // 读取失败/不完整（只读到 0 页或不足库中一半）：此时「没匹配到」只代表没读到，
      // 不能判定画布被删除。为 true 时隐藏「待删除」区块，避免误删。
      compareReadIncomplete: false,
      compareMissingUncertainCount: 0,
      compareNewCount: 0,
      compareDbCount: 0,
      deletingPages: false,
      // 导出到禅道（single 布局：整份冒烟压成 1 条用例，标题=文件名）
      exportingSmoke: false,
    }
  },
  computed: {
    // {pageId: 已运行秒数}
    runningMap() {
      const map = {}
      for (const r of this.runningPages || []) map[r.page_id] = r.elapsed_sec || 0
      return map
    },
    filteredCases() {
      return this.allCases.filter(c => this.caseFilter === 'all' || c.sourceCanvasId === this.caseFilter)
    },
    filteredSmoke() {
      return this.allSmoke.filter(c => this.caseFilter === 'all' || c.sourceCanvasId === this.caseFilter)
    },
    groupedCases() {
      const map = new Map()
      for (const c of this.filteredCases) {
        const key = c.module || '未分类'
        if (!map.has(key)) {
          map.set(key, {
            key,
            title: '📁 ' + key + `（${this.filteredCases.filter(x => (x.module || '未分类') === key).length} 条）`,
            items: [],
          })
        }
        map.get(key).items.push(c)
      }
      return Array.from(map.values())
    },
    allCases() {
      const out = []
      for (const p of this.pages) {
        const source = this.canvasLabel(p)
        for (const tc of this.parseArr(p.page_testcases_json)) {
          const inner = tc.testcase || tc
          out.push({
            module: tc.module || inner.module || '',
            title: inner.title || inner.name || inner.case_name || '',
            precondition: inner.precondition || inner.pre_condition || '',
            steps: Array.isArray(inner.steps) ? inner.steps.length : (inner.steps ? 1 : 0),
            sourceCanvas: source,
            sourceCanvasId: p.id,
          })
        }
      }
      return out
    },
    allSmoke() {
      const out = []
      for (const p of this.pages) {
        const source = this.canvasLabel(p)
        for (const tc of this.parseArr(p.page_smoke_json)) {
          const inner = tc.testcase || tc
          out.push({
            module: tc.module || inner.module || '',
            title: inner.title || inner.name || inner.case_name || '',
            sourceCanvas: source,
            sourceCanvasId: p.id,
          })
        }
      }
      return out
    },
    folderGroups() {
      const map = new Map()
      for (const p of this.pages) {
        const folder = (p.folder || '').trim()
        if (!map.has(folder)) {
          map.set(folder, { path: folder, pages: [], allSelected: false, indeterminate: false, selectedCount: 0 })
        }
        map.get(folder).pages.push(p)
      }
      for (const fg of map.values()) {
        const selected = fg.pages.filter(p => p.selected).length
        fg.selectedCount = selected
        fg.allSelected = selected === fg.pages.length && fg.pages.length > 0
        fg.indeterminate = selected > 0 && selected < fg.pages.length
      }
      return Array.from(map.values()).sort((a, b) => (a.path || '').localeCompare(b.path || ''))
    },
    filteredFolderGroups() {
      if (!this.folderFilter) return this.folderGroups
      return this.folderGroups.filter(fg => fg.path === this.folderFilter)
    },
    filteredPages() {
      if (!this.folderFilter) return this.pages
      return this.pages.filter(p => (p.folder || '').trim() === this.folderFilter)
    },
    totalSelectedCount() {
      return (this.filteredPages || []).filter(p => p.selected).length
    },
    globalAllSelected: {
      get() {
        const pages = this.filteredPages || []
        return pages.length > 0 && pages.every(p => p.selected)
      },
      set(val) {
        this.onGlobalSelectAll(val)
      }
    },
    globalIndeterminate() {
      const selected = this.totalSelectedCount
      const total = (this.filteredPages || []).length
      return selected > 0 && selected < total
    },
    isRunning() {
      const protoBusy = Boolean(
        this.proto && ['extracting', 'structuring', 'clarifying', 'designing'].includes(this.proto.status)
      )
      const pageBusy = Array.isArray(this.pages) && this.pages.some(p => p && p.stage_status === 'extracting')
      return protoBusy || pageBusy
    },
    // 比对目标 = 看板上勾选的画布。与「删除选中画布」保持一致：用 this.pages 而不是
    // filteredPages，否则文件夹筛选会把「已勾选但被筛掉」的画布漏掉，删/比对范围就不一致。
    compareTargetIds() {
      return (this.pages || []).filter(p => p && p.selected).map(p => p.id)
    },
    compareTargetCount() {
      return this.compareTargetIds.length
    },
    compareHint() {
      if (!(this.pages || []).length) return '尚未读取到画布，请先刷新'
      if (!this.compareTargetCount) return '请先在「画布任务看板」勾选要比对的画布'
      return `将用当前需求链接重新读取并比对勾选的 ${this.compareTargetCount} 张画布（零模型调用、不写库），确认差异后才替换`
    },
    compareChangedCount() {
      return (this.compareItems || []).filter(x => x.changed).length
    },
    /** ① 内容有变化（含无法自动对齐、需手动选新页的） */
    compareReplaceItems() {
      return (this.compareItems || []).filter(x => !x.missing)
    },
    /** ② 新原型里已不存在 → 勾选即删除 */
    compareMissingItems() {
      return (this.compareItems || []).filter(x => x.missing)
    },
    compareReplacePicked() {
      return this.compareReplaceItems.filter(x => x._checked)
    },
    compareMissingPicked() {
      return this.compareMissingItems.filter(x => x._checked)
    },
    compareAddPicked() {
      return (this.compareAdditions || []).filter(x => x._checked)
    },
    compareSyncTotal() {
      return this.compareReplacePicked.length
        + this.compareMissingPicked.length
        + this.compareAddPicked.length
    },
    /** 比对入口是否锁住（比对中 或 确认框已弹出正在提交）→ 模板据此禁用按钮 */
    compareLocked() {
      return this.compareBusy || this._compareSubmitting
    },
    /** 同步（写库）入口是否锁住 → 防止不可逆操作被重复提交 */
    compareSyncing() {
      return this.compareReplacing || this._compareSyncSubmitting
    },
  },
  watch: {
    // 切到「用例集合」tab 时才需要逐页用例产物（allCases/allSmoke 会遍历
    // page_testcases_json / page_smoke_json），首屏 light 模式不含这些字段，
    // 因此在这里按需补拉全量详情。
    activeTab(val) {
      if (val === 'cases') this.ensureFullDetail()
    }
  },
  mounted() {
    // protoId 必须是数字 pk；非数字（如 'new'）说明入口错误，跳过 loadDetail 避免 404 报错
    if (this.protoId && !isNaN(Number(this.protoId))) {
      this.loadDetail()
    }
  },
  beforeDestroy() {
    this.stopPoll()
    // 离开页面时停掉比对轮询，避免组件已销毁还在发请求
    if (this.compareTimer) {
      clearTimeout(this.compareTimer)
      this.compareTimer = null
    }
    // 作废所有在途轮询，并释放重入锁，防止下次进入页面按钮已被锁死
    this._comparePollGen += 1
    this._compareSubmitting = false
    this._compareSyncSubmitting = false
    // 防抖没到点就离开页面时，必须补一次写回，否则最后一次勾选会丢
    if (this._selTimer) {
      clearTimeout(this._selTimer)
      this._selTimer = null
      this.flushSelectionSave()
    }
  },
  methods: {
    // ---------- 画布局部比对 / 替换 ----------
    matchedLabel(v) {
      return ({
        item_cid: '画布唯一ID', page_no_name: '页码+名称', name_unique: '名称唯一',
        content: '内容相似(疑似改名)', ambiguous: '同名需手选',
        not_found: '未找到', no_baseline: '缺旧基线',
      })[v] || v || '-'
    },
    basisLabel(v) {
      return ({
        screenshot_sha256: '截图哈希', text_fallback: '文本指纹(截图哈希缺失)',
        name_changed: '名称变更', none: '不适用',
      })[v] || v || '-'
    },
    async exportSmokeZentao() {
      // 直接从各画布的 page_smoke_json 取完整字段（列表 computed 只保留了标题/模块），
      // 口径与后端「未传 cases 时」的兜底一致，避免导出空步骤。
      const cases = []
      for (const p of this.pages) {
        if (this.caseFilter !== 'all' && p.id !== this.caseFilter) continue
        const source = this.canvasLabel(p)
        for (const tc of this.parseArr(p.page_smoke_json)) {
          const inner = tc.testcase || tc
          const title = inner.title || inner.name || inner.case_name || ''
          if (!title) continue
          cases.push({
            sourceCanvas: source,
            module: tc.module || inner.module || '',
            title,
            precondition: inner.precondition || tc.precondition || '',
            stepsList: inner.steps || tc.test_steps || [],
            expected: inner.pass_criteria || tc.pass_criteria || inner.expected || '',
            priority: tc.priority || inner.priority || 'P0',
          })
        }
      }
      if (!cases.length) {
        this.$message.warning('当前筛选范围内没有冒烟用例可导出')
        return
      }
      const name = ((this.proto && this.proto.title) || '冒烟用例') + '_冒烟测试'
      this.exportingSmoke = true
      try {
        const res = await request({
          url: `${this.base()}/${this.protoId}/export-smoke-zentao/`,
          method: 'post',
          responseType: 'blob',
          data: {
            cases,
            layout: 'single',   // 整份冒烟压成 1 条用例
            case_title: name,   // 用例标题 = 文件名主名，保证两处一致
            format: 'xlsx',
          },
        })
        const blob = res instanceof Blob ? res : new Blob([res && res.data ? res.data : res])
        const url = window.URL.createObjectURL(blob)
        const a = document.createElement('a')
        a.href = url
        a.download = `${name}.xlsx`
        document.body.appendChild(a)
        a.click()
        document.body.removeChild(a)
        window.URL.revokeObjectURL(url)
        this.$message.success(`已把 ${cases.length} 条冒烟导出为 1 条禅道用例：${name}`)
      } catch (e) {
        this.$message.error('导出失败：' + (e.message || e))
      } finally {
        this.exportingSmoke = false
      }
    },
    async startCompare() {
      // 防重入：比对中 / 确认框已弹出 / 正在提交，一律忽略重复点击。
      // 连点的后果不是"多弹一次框"这么轻：会并发 POST 出两个比对任务，
      // 并叠加多条 2 秒轮询循环，主线程被刷爆后表现为整个看板卡死。
      if (this.compareBusy || this._compareSubmitting) {
        // 自愈：确认框被浏览器挂起等异常情况下，锁可能残留且 compareBusy 未置位
        if (this._compareSubmitting && !this.compareBusy
            && Date.now() - this._compareLockAt > 30 * 1000) {
          this._compareSubmitting = false
        } else {
          this.$message.warning('比对已在进行中，请等待本轮完成，无需重复点击')
          return
        }
      }
      const count = this.compareTargetCount
      if (!count) {
        this.$message.warning('请先在「画布任务看板」勾选要比对的画布')
        return
      }
      this._compareSubmitting = true
      this._compareLockAt = Date.now()
      try {
        await this.$confirm(
          `将用当前需求链接重新读取原型（零模型调用、不写库），比对勾选的 ${count} 张画布有无变化。\n\n` +
          `读取会逐页扫描整个链接（约 3-5 分钟），但只分析这 ${count} 张；比对完成后会弹出差异清单，由你确认后才替换。`,
          '比对选中画布', { type: 'info', confirmButtonText: '开始比对', cancelButtonText: '取消' }
        )
      } catch (e) {
        this._compareSubmitting = false
        return
      }
      this._compareSubmitting = false
      this.compareBusy = true
      this.compareId = ''
      // 清空上一轮结论，避免旧的「读取不完整」告警残留到本轮
      this.compareReadIncomplete = false
      this.compareMissingUncertainCount = 0
      this.compareItems = []
      this.compareAdditions = []
      this.compareWarnings = []
      try {
        const res = await request({
          url: `${this.base()}/${this.protoId}/compare-pages/`,
          method: 'post',
          // force：上一次轮询超时后允许强制重开（后端可能残留 status=running 的死任务）
          data: { page_ids: this.compareTargetIds, force: !!this._compareForceNext },
        })
        this._compareForceNext = false
        this.compareId = res.data.compare_id
        this._compareStartAt = Date.now()
        this.$message({
          type: 'success', duration: 6000, showClose: true,
          message: res.data.message || '已提交比对，正在轻量重读当前需求链接…',
        })
        this.pollCompare()
      } catch (e) {
        this.compareBusy = false
        this.$message.error('提交比对失败：' + (e.response?.data?.detail || e.message))
      }
    },
    pollCompare() {
      if (this.compareTimer) {
        clearTimeout(this.compareTimer)
        this.compareTimer = null
      }
      // 代际号：每轮轮询一个 gen，只有最新一代的 tick 才允许续期。
      // 避免历史遗留的 tick 链（旧比对未结束/重复提交）与新的一起并行发请求。
      const gen = ++this._comparePollGen
      const tick = async () => {
        if (gen !== this._comparePollGen) return
        if (!this.compareBusy || !this.compareId) return
        if (Date.now() - this._compareStartAt > 10 * 60 * 1000) {
          this.compareBusy = false
          this.compareTimer = null
          // 下一轮点击强制重开：后端可能残留 status=running 的死任务，否则会一直被"接管"
          this._compareForceNext = true
          this.$message.error('比对超时（10 分钟），请检查链接是否可访问后重试')
          return
        }
        try {
          const res = await request({
            url: `${this.base()}/${this.protoId}/compare-pages/`,
            method: 'get',
            params: { compare_id: this.compareId },
          })
          const d = res.data
          // 请求期间又开了新一轮比对：本轮结果直接丢弃，不覆盖新状态
          if (gen !== this._comparePollGen) return
          if (d.status === 'done') {
            this.compareBusy = false
            this.compareTimer = null
            this.compareUnreliable = !!d.unreliable
            this.compareReadIncomplete = !!d.read_incomplete
            this.compareMissingUncertainCount = d.missing_uncertain_count || 0
            this.compareNewCount = d.new_page_count || 0
            this.compareDbCount = d.db_page_count || 0
            this.compareItems = (d.items || []).map(x => ({
              ...x,
              // 读取不可靠/不完整时一律不自动勾选，避免把空白页误判成「有变化」而误替换；
              // 「原型中已不存在」是删除操作（不可逆），一律默认不勾选。
              _checked: !!x.changed && !x.missing && !d.unreliable,
              _chosen: x.matched_by === 'ambiguous' ? null : (x.new_page_no || null),
            }))
            // 新增画布默认不勾选：新增会往库里建行，交给用户显式确认
            this.compareAdditions = (d.additions || []).map(x => ({ ...x, _checked: false }))
            this.compareWarnings = d.warnings || []
            this.compareDialogVisible = true
            if (this.compareReadIncomplete) {
              // 读取不完整时"没有差异"不代表一致，不能提示"无需同步"
              this.$message.warning('本次读取不完整，未做「画布已删除」判定，请先修复链接读取后重新比对')
            } else if (!this.compareChangedCount
                && !this.compareMissingItems.length
                && !this.compareAdditions.length) {
              this.$message.info('比对完成：库中画布与原型一致，无需同步')
            }
            return
          }
          if (d.status === 'failed') {
            this.compareBusy = false
            this.compareTimer = null
            this.$message.error('比对失败：' + (d.error || '未知错误'))
            return
          }
        } catch (e) {
          // 单次轮询失败不中断（后端刚重启/网络抖动），继续等下一轮
        }
        this.compareTimer = setTimeout(tick, 2000)
      }
      this.compareTimer = setTimeout(tick, 2500)
    },
    async confirmCompareSync() {
      // 防重入：确认框打开到写库返回之间连点会重复调用 apply-page-replacements，
      // 而替换/删除是不可逆写库，重复提交风险远大于"卡一下"。
      if (this.compareReplacing || this._compareSyncSubmitting) {
        this.$message.warning('同步已在进行中，请等待完成')
        return
      }
      const replaceItems = (this.compareReplaceItems || []).filter(x => x._checked)
      const missingItems = (this.compareMissingItems || []).filter(x => x._checked)
      const addItems = (this.compareAdditions || []).filter(x => x._checked)
      if (!replaceItems.length && !missingItems.length && !addItems.length) {
        this.$message.warning('请至少勾选一类要同步的画布')
        return
      }
      const mapping = {}
      for (const x of replaceItems) {
        if (x.matched_by === 'ambiguous') {
          if (!x._chosen) {
            this.$message.warning(`P${x.page_no} ${x.page_name} 请先选择对应的新画布`)
            return
          }
          mapping[x.page_id] = x._chosen
        }
      }
      const label = x => `P${x.page_no} ${x.page_name || '未命名'}`
      const blocks = []
      if (replaceItems.length) {
        const renamed = replaceItems.filter(x => x.name_changed && x.new_page_name)
        blocks.push(`【替换 ${replaceItems.length} 张】${replaceItems.map(label).join('、')}\n`
          + '  只覆盖原文/标注/截图；这些画布的旧派生产物（摘要/澄清/测试点/用例/冒烟/AI原始）'
          + '会被清空，融合需求与聚合里的旧条目一并摘除。'
          + (renamed.length
            ? `\n  其中 ${renamed.length} 张鉴定为「改名」，会同步更新库中画布名：`
              + renamed.map(x => `${x.page_name} → ${x.new_page_name}`).join('、')
              + '（摘要段头/模块拆分/融合需求里的旧名一起改）。'
            : ''))
      }
      if (missingItems.length) {
        blocks.push(`【删除 ${missingItems.length} 张】${missingItems.map(label).join('、')}\n`
          + '  ⚠️ 不可逆：画布行、逐页产物、结构化需求、摘要段落、测试点/用例/冒烟旧条目都会清理。')
      }
      if (addItems.length) {
        blocks.push(`【新增 ${addItems.length} 张】${addItems.map(label).join('、')}\n`
          + '  只建空行并纳入后续流程，不生成任何产物。')
      }
      this._compareSyncSubmitting = true
      try {
        await this.$confirm(
          `将同步以下画布：\n\n${blocks.join('\n\n')}\n\n` +
          `其余画布不受影响；替换/删除会使原「生成用例批准」失效，需重新确认。\n` +
          `同步后请按 结构化 → 澄清 → 测试点 → 用例 依次重跑对应画布。`,
          '确认同步画布', { type: 'warning', confirmButtonText: '确认同步', cancelButtonText: '取消' }
        )
      } catch (e) {
        this._compareSyncSubmitting = false
        return
      }
      this._compareSyncSubmitting = false
      this.compareReplacing = true
      try {
        const res = await request({
          url: `${this.base()}/${this.protoId}/apply-page-replacements/`,
          method: 'post',
          data: {
            compare_id: this.compareId,
            page_ids: replaceItems.map(x => x.page_id),
            mapping,
            delete_page_ids: missingItems.map(x => x.page_id),
            add_page_nos: addItems.map(x => x.page_no),
          },
        })
        this.compareDialogVisible = false
        this.$message({
          type: 'success', duration: 10000, showClose: true,
          message: res.data.message || '同步完成',
        })
        // 同步后主动清掉图片预览缓存，否则「卡片已换新图、点开详情仍是旧图」
        this.invalidateShotCache()
        this.loadDetail()
      } catch (e) {
        // 409 = 画布正在生成中（后端已给出画布名与已运行时长），提示「未同步」而非「同步失败」
        const st = e.response?.status
        this.$message.error((st === 409 ? '未同步：' : '同步失败：')
          + (e.response?.data?.detail || e.message))
      } finally {
        this.compareReplacing = false
      }
    },
    /** 删除产品已从原型移除的画布：按 id 精确删，弹窗二次确认（不可逆） */
    async deleteSelectedPages() {
      // 防重入：确认框关掉到请求返回之间按钮虽已 loading，但函数仍可能被重复触发
      if (this.deletingPages) return
      const chosen = (this.pages || []).filter(p => p.selected)
      if (!chosen.length) {
        this.$message.warning('请先勾选要删除的画布')
        return
      }
      const names = chosen.map(p => `P${p.page_no} ${p.page_name || '未命名画布'}`).join('、')
      try {
        await this.$confirm(
          `确认删除以下 ${chosen.length} 张画布？\n${names}\n\n` +
          `⚠️ 该操作不可逆：画布行、逐页产物（摘要/澄清/测试点/用例）、读取产物中的页面条目，\n` +
          `以及结构化需求条目、需求摘要对应段落、模块拆分里的画布名都会被删除；\n` +
          `该画布独占的模块会整体移除（连同其 PCI/风险条目），后续不再为它生成任何测试点。\n` +
          `全局测试点/用例/冒烟/AI原始/已采纳汇总里由该画布产出的条目会被扣除，\n` +
          `澄清清单里只由该画布提出的条目会被清除（其它画布也提出过的、人工补充的都保留）。\n` +
          `已有 Excel 与质量报告作废；因测试点变化，原「生成用例批准」会失效，需重新确认。\n` +
          `文件夹筛选只影响查看，不影响本次删除范围。`,
          '删除画布（不可逆）',
          { type: 'warning', confirmButtonText: '确认删除', cancelButtonText: '取消',
            confirmButtonClass: 'el-button--danger' }
        )
      } catch (e) {
        return
      }
      this.deletingPages = true
      try {
        const res = await request({
          url: `${this.base()}/${this.protoId}/delete-pages/`,
          method: 'post',
          data: { page_ids: chosen.map(p => p.id) },
        })
        this.$message({ type: 'success', duration: 8000, showClose: true,
          message: res.data.detail || '删除完成' })
        if (this.focused && chosen.some(p => p.id === this.focused.id)) {
          this.drawerVisible = false
          this.focused = null
        }
        this.invalidateShotCache()
        await this.loadDetail()
      } catch (e) {
        // 409 = 画布正在生成中，删除只能等它跑完（没有强制重跑入口），故与 runCanvasStage 一致用「未删除」
        const st = e.response?.status
        this.$message.error((st === 409 ? '未删除：' : '删除失败：')
          + (e.response?.data?.detail || e.message))
      } finally {
        this.deletingPages = false
      }
    },
    base() {
      // ⚠️ 必须带 `/api` 前缀。后端真实路由是 `path('api/requirement-analysis/', ...)`，
      // 不带 /api 的形态**只有 log-viewer / log-raw 两个别名**，其余接口一律 404。
      //
      // 实测（容器内带鉴权，排除 SPA 兜底干扰）：
      //   /requirement-analysis/api/modao/80/clarify/      -> 404
      //   /api/requirement-analysis/api/modao/80/clarify/  -> 200  ← 正确
      //
      // ⚠️ 别用 `curl` 看不带 /api 的地址来判断"通不通"：nginx 对 GET 会返回
      // SPA 兜底（200 + index.html），看起来是通的，其实是假的。POST 才会露出 404。
      return '/requirement-analysis/api/modao'
    },
    shotUrl(rel) {
      if (!rel) return ''
      // 已经是 http(s)/data 开头（已拼好）就直接返回；否则按相对 MEDIA_ROOT 路径拼接
      if (/^(https?:|data:)/i.test(rel)) return rel
      let path = rel.replace(/^\/+/, '')
      // 后端模型存的是相对 MEDIA_ROOT 的路径（如 modao/<uuid>/page_1.jpg）
      if (!path.startsWith('media/')) path = 'media/' + path
      return '/' + path
    },
    shotPreviewList(p) {
      if (!p) return []
      // ⚠️ 缓存必须和「当前截图」绑定（2026-12-02 修复）：
      // 替换/删除画布后 loadDetail() 用 {...old, ...p} 合并对象，会把旧对象上的
      // _previewList 一起继承下来（后端数据里没有这个前端私有字段，覆盖不掉），
      // 结果卡片缩略图（:src 直接读 screenshot）已是新图，点开放大预览仍是旧图。
      // 用签名校验：screenshot / screenshot_segments 任一变化就立即重算。
      const sig = (p.screenshot || '') + '|' + (p.screenshot_segments || '')
      if (p._previewList && p._previewSig === sig) return p._previewList
      // 优先使用分段截图（超长画布被拆成多段）；否则仅主图
      const segs = this.parseArr(p.screenshot_segments)
      const list = segs.length ? segs.map(s => this.shotUrl(s)) : (p.screenshot ? [this.shotUrl(p.screenshot)] : [])
      p._previewSig = sig
      p._previewList = list
      return list
    },
    /** 替换/删除画布后主动清掉所有预览缓存，避免 el-image 放大图停留在旧截图 */
    invalidateShotCache() {
      ;(this.pages || []).forEach(p => { p._previewList = null; p._previewSig = '' })
      if (this.focused) { this.focused._previewList = null; this.focused._previewSig = '' }
    },
    canvasLabel(p) {
      return (p.parent_name ? (p.parent_name + ' / ') : '') + (p.page_name || ('P' + p.page_no))
    },
    /** 运行时长展示：<60s 显示秒，否则显示分（避免「生成中 420 秒」这种读起来费劲的文案） */
    fmtElapsed(sec) {
      const s = Math.max(0, Number(sec) || 0)
      if (s < 60) return `${Math.round(s)} 秒`
      return `${Math.floor(s / 60)} 分 ${String(Math.round(s % 60)).padStart(2, '0')} 秒`
    },
    /** 提交前拉取后端实时运行状态（不依赖 3 秒轮询），顺带刷新本地的运行中标记 */
    async fetchRunningState() {
      try {
        const res = await request({ url: `${this.base()}/${this.protoId}/running/`, method: 'get' })
        const d = res.data || {}
        this.runningPages = d.running_pages || []
        this.protoRunning = d.proto_running || null
        return d
      } catch (e) {
        return null   // 探测失败不阻塞提交，交给后端 409 兜底
      }
    },
    stageMeta(stage, status) {
      if (status === 'failed') return { label: '失败', type: 'danger' }
      if (status === 'extracting') return { label: '读取中', type: 'warning' }
      if (status === 'needs_rerun') return { label: '需重跑', type: 'warning' }
      const map = {
        0: { label: '待读取', type: 'info' },
        1: { label: '已通读', type: 'success' },
        2: { label: '已澄清', type: 'success' },
        3: { label: '已设计', type: 'success' },
        4: { label: '已生成', type: 'success' },
      }
      return map[stage] || { label: '阶段' + stage, type: 'info' }
    },
    parseArr(s) {
      if (!s) return []
      if (Array.isArray(s)) return s
      try {
        const v = JSON.parse(s)
        return Array.isArray(v) ? v : (v.data && Array.isArray(v.data) ? v.data : [])
      } catch (e) {
        return []
      }
    },
    pretty(s) {
      if (!s) return ''
      try {
        return JSON.stringify(JSON.parse(s), null, 2)
      } catch (e) {
        return s
      }
    },
    async loadDetail() {
      if (this._polling) return
      this._polling = true
      this.loading = true
      try {
        // 性能与防超时修复（2026-11-06）：
        // 轮询一律使用轻量模式（?light=1），仅跟踪画布状态和任务进度（约 112KB / 0.5s）。
        // 绝不反复轮询全量详情（6.8MB），彻底避免网络与 Socket 队列拥塞导致 300000ms 超时。
        // 全量业务产物（用例/测试点/摘要）由 ensureFullDetail() 按需拉取并缓存在内存中。
        const res = await request({ url: `${this.base()}/${this.protoId}/`, method: 'get', params: { light: 1 } })

        // 合并 proto 基础状态字段，保留已有的全量重度字段
        this.proto = {
          ...this.proto,
          ...res.data,
          testcases_json: res.data.testcases_json !== undefined ? res.data.testcases_json : this.proto?.testcases_json,
          final_testpoints_json: res.data.final_testpoints_json !== undefined ? res.data.final_testpoints_json : this.proto?.final_testpoints_json,
          extracted_json: res.data.extracted_json !== undefined ? res.data.extracted_json : this.proto?.extracted_json,
          smoke_json: res.data.smoke_json !== undefined ? res.data.smoke_json : this.proto?.smoke_json,
        }

        // 运行中画布：后端在 detail 里带出进程内锁快照（light/full 都有），
        // 以服务端为准覆盖本地乐观标记，锁释放后自动消失。
        this.runningPages = res.data.running_pages || []
        this.protoRunning = res.data.proto_running || null
        const incoming = (res.data.pages || []).slice().sort((a, b) => (a.page_no || 0) - (b.page_no || 0))
        // 勾选状态以服务端为准（它已持久化），但用户刚点、还没写回完成的改动
        // 不能被轮询结果覆盖 —— 否则会出现"勾了又被弹回去"的抖动。
        const pending = this.pendingSelection
        const oldMap = new Map((this.pages || []).map(x => [x.id, x]))
        this.pages = incoming.map(p => {
          const old = oldMap.get(p.id)
          const targetSelected = (pending && Object.prototype.hasOwnProperty.call(pending, p.id)) ? pending[p.id] : p.selected
          if (old &&
              old.stage_status === p.stage_status &&
              old.current_stage === p.current_stage &&
              old.page_name === p.page_name &&
              old.selected === targetSelected &&
              old.error_message === p.error_message &&
              old.recognition_note === p.recognition_note &&
              old.screenshot === p.screenshot) {
            return old
          }
          return {
            ...old,
            ...p,
            // 保持可能已加载的重度业务产物不被 light 模式覆盖
            page_summary: p.page_summary !== undefined ? p.page_summary : (old ? old.page_summary : undefined),
            page_clarification: p.page_clarification !== undefined ? p.page_clarification : (old ? old.page_clarification : undefined),
            page_testpoints_json: p.page_testpoints_json !== undefined ? p.page_testpoints_json : (old ? old.page_testpoints_json : undefined),
            page_testcases_json: p.page_testcases_json !== undefined ? p.page_testcases_json : (old ? old.page_testcases_json : undefined),
            page_smoke_json: p.page_smoke_json !== undefined ? p.page_smoke_json : (old ? old.page_smoke_json : undefined),
            selected: targetSelected,
          }
        })
        if (this.focused && this.focused.id) {
          // 保持抽屉聚焦对象同步到更新后的新页面对象（保留已有的重字段）
          const fid = this.focused.id
          const found = (this.pages || []).find(x => x.id === fid)
          if (found) this.focused = found
        }
        this.pollFailCount = 0
        if (this.isRunning) {
          this.startPoll()
        } else {
          this.stopPoll()
        }
      } catch (e) {
        this.pollFailCount = (this.pollFailCount || 0) + 1
        if (this.pollFailCount >= 5) {
          this.stopPoll()
          this.$message.error('加载失败次数过多已停止轮询：' + (e.response?.data?.detail || e.message))
        } else {
          console.warn('[canvas-board] 轮询刷新失败:', e?.message)
        }
      } finally {
        this.loading = false
        this._polling = false
      }
    },
    /**
     * 按需补拉全量详情（含逐页用例产物）。
     *
     * 首屏走 light 模式省掉 1091KB 的 page_testcases_json / page_summary /
     * page_testpoints_json / page_smoke_json，只有这两处真正需要它们：
     *   ① 切到「用例集合」tab（allCases / allSmoke 要遍历逐页用例）
     *   ② 打开「进入当前阶段」抽屉（focused.page_* 要渲染各阶段产物）
     * 拉过一次就置 _fullLoaded，不重复请求。
     */
    async ensureFullDetail() {
      if (this._fullLoaded || this._fullLoading) return
      this._fullLoading = true
      try {
        const res = await request({ url: `${this.base()}/${this.protoId}/`, method: 'get' })
        this.runningPages = res.data.running_pages || []
        this.protoRunning = res.data.proto_running || null
        const incoming = (res.data.pages || []).slice().sort((a, b) => (a.page_no || 0) - (b.page_no || 0))
        const pending = this.pendingSelection
        const oldMap = new Map((this.pages || []).map(x => [x.id, x]))
        this.pages = incoming.map(p => {
          const old = oldMap.get(p.id) || {}
          return {
            ...old,
            ...p,
            selected: (pending && Object.prototype.hasOwnProperty.call(pending, p.id)) ? pending[p.id] : p.selected,
          }
        })
        // 顶层字段（testcases_json/merged_testcases_json 等）也一并补上，
        // 但保留轻量阶段已有的 proto 结构，避免覆盖掉首屏正在用的字段
        this.proto = { ...this.proto, ...res.data }
        this._fullLoaded = true
        // 抽屉正开着时，把 focused 指向新对象，产物区域才能渲染出来
        if (this.focused) {
          const again = this.pages.find(p => p.id === this.focused.id)
          if (again) this.focused = again
        }
      } catch (e) {
        // 补拉失败不影响首屏查看，用户仍能看到画布卡片
        console.warn('[canvas-board] 补拉全量详情失败:', e?.message)
      } finally {
        this._fullLoading = false
      }
    },
    /**
     * 把勾选结果写回服务端。
     *
     * 为什么要持久化：勾选状态原本只活在当前页面的内存里，
     * 一旦刷新/重新进入，旧的勾选被丢弃、全部回到默认值，
     * 用户每次都要重新取消一遍不需要的画布。
     *
     * 合并写：用 300ms 防抖 + 累积变更集，连点多个画布只发一次请求，
     * 避免逐个点击打出一串请求。
     */
    queueSelectionSave(id, selected) {
      this.pendingSelection[id] = selected
      if (this._selTimer) clearTimeout(this._selTimer)
      this._selTimer = setTimeout(() => this.flushSelectionSave(), 300)
    },
    async flushSelectionSave() {
      this._selTimer = null
      const items = Object.entries(this.pendingSelection)
        .map(([id, selected]) => ({ id: Number(id), selected }))
      if (!items.length) return
      // 先清空待写集合：写入期间的再次点击会进入新的批次
      this.pendingSelection = {}
      try {
        await request({
          url: `${this.base()}/${this.protoId}/update-pages/`,
          method: 'post',
          data: { pages: items },
        })
      } catch (e) {
        this.$message.error('画布勾选状态保存失败：'
          + (e.response?.data?.detail || e.message))
      }
    },
    async openCanvas(p) {
      // 抽屉要渲染 page_summary / page_testpoints_json / page_testcases_json /
      // page_smoke_json 等逐页产物，首屏 light 模式没有这些字段 ⇒ 先补拉全量。
      // 已拉过（_fullLoaded）时 ensureFullDetail 会立即返回，无额外请求。
      this.focused = p
      this.drawerVisible = true
      if (!this._fullLoaded) {
        await this.ensureFullDetail()
      }
    },
    /** 画布产物保存后：刷新列表并保持抽屉停在同一个画布上（loadDetail 会替换 pages 数组） */
    async onArtifactSaved() {
      const id = this.focused && this.focused.id
      await this.loadDetail()
      if (id) {
        const fresh = this.pages.find(x => x.id === id)
        if (fresh) this.focused = fresh
      }
    },
    onGlobalSelectAllChange(val) {
      this.onGlobalSelectAll(val)
    },
    onGlobalSelectAll(selected) {
      const targetPages = this.filteredPages || []
      if (!targetPages.length) return
      for (const p of targetPages) {
        p.selected = selected
        this.pendingSelection[p.id] = selected
      }
      this.flushSelectionSave()
      this.$message.success(selected ? `已全部勾选 ${targetPages.length} 个画布` : '已全部取消勾选')
    },
    onFolderSelectAll(fg) {
      const selected = fg.allSelected
      for (const p of fg.pages) {
        p.selected = selected
        this.queueSelectionSave(p.id, selected)
      }
    },
    onCanvasSelect(p, fg) {
      const selected = fg.pages.filter(x => x.selected).length
      fg.selectedCount = selected
      fg.allSelected = selected === fg.pages.length && fg.pages.length > 0
      fg.indeterminate = selected > 0 && selected < fg.pages.length
      // 单画布勾选也要落库：这是"下次进来记住上次选择"的关键一步
      this.queueSelectionSave(p.id, !!p.selected)
    },
    async onFolderBatchAction(fg, action) {
      const selectedPages = fg.pages.filter(p => p.selected)
      if (!selectedPages.length) {
        this.$message.warning('请先勾选要运行的画布')
        return
      }
      const estimatedTokens = selectedPages.length * 500 * 1.5
      const actionLabels = { 'struct': '需求结构化', 'clarify': '需求澄清', 'design': '测试设计', 'generate-cases': '生成用例' }
      const actionLabel = actionLabels[action] || action

      const missingSummary = selectedPages.filter(p => !(p.page_summary || '').trim()).length
      const summaryWarn = (['design', 'generate-cases'].includes(action) && missingSummary)
        ? `\n\n⚠️ 其中 ${missingSummary} 个画布还没有①结构化摘要，将用「本画布原文+澄清结论」兜底生成（建议先跑结构化，模块拆分更准）。`
        : ''
      try {
        await this.$confirm(
          `将为文件夹「${fg.path || '未分组'}」下的 ${selectedPages.length} 个画布运行【${actionLabel}】，预计消耗 token 约 ${Math.round(estimatedTokens)} 个。${summaryWarn}\n\n是否继续？批量执行将按顺序串行排队。\n可随时点页面顶部「刷新」查看进度。`,
          `${actionLabel} · 批量确认`,
          {
            distinguishCancelAndClose: true,
            confirmButtonText: '继续批量',
            cancelButtonText: '取消',
            type: 'info',
          }
        )
        const ok = await this.runCanvasStage(action, { id: selectedPages.map(p => p.id) })
        // 只有接口真的成功才提示"已提交"，失败时 runCanvasStage 已弹过具体错误
        if (ok) {
          this.$message.success(`已为文件夹「${fg.path || '未分组'}」的 ${selectedPages.length} 个画布提交【${actionLabel}】，请稍候`)
        }
      } catch (err) {
        // 点「取消 / 关闭」确认框 = 什么都不做。
        //
        // ⚠️ 这里曾有两个 bug，都会造成"点了取消反而继续执行"：
        //   1) 形参命名为 action，遮蔽了外层入参 → 传下去的是 'cancel' → 拼出
        //      `.../80/cancel/` → 每台设备 404；
        //   2) 更严重的是**取消了还逐个画布发请求**（原意是想"退化成逐个执行"）——
        //      点「取消」的语义就是中止，绝不能再发任何执行请求。
        //      Element Plus 的 $confirm 在 distinguishCancelAndClose 下
        //      取消会 reject 出字符串 'cancel'，这里必须直接忽略。
        if (err !== 'cancel' && err !== 'close') {
          // 非取消类异常（极少见）才提示，避免静默失败
          this.$message.warning(`批量提交未执行：${err && err.message ? err.message : err}`)
        }
      }
    },
    /** 画布级前置校验：③测试设计/④生成用例依赖①结构化摘要，缺失时给出明确提示 */
    async ensureRequirementReady(page, action) {
      if (!['design', 'generate-cases'].includes(action)) return true
      if (Array.isArray(page.id)) return true            // 批量运行：不逐个确认，直接放行
      if ((page.page_summary || '').trim()) return true  // 已有结构化摘要
      const hasInput = (page.page_clarification || '').trim()
      try {
        await this.$confirm(
          `画布「${this.canvasLabel(page)}」还没有①结构化摘要（page_summary 为空）。\n\n` +
          (hasInput
            ? '继续的话，后端会用「本画布原文 + 已填澄清结论」兜底生成，模块拆分可能不如结构化后准确。'
            : '该画布也没有可用的原文/澄清内容，后端会直接中止生成（避免凭空编造无关用例）。') +
          '\n\n建议先点「🔧 结构化」，再生成测试点。仍要继续吗？',
          '该画布尚未结构化',
          { type: 'warning', confirmButtonText: '仍然继续', cancelButtonText: '先去结构化' }
        )
        return true
      } catch (e) {
        return false
      }
    },
    /**
     * 重跑覆盖预警（2026-12-01）：
     * 后端 modao_design 会算 is_rerun / rerun_page_count / rerun_testpoint_count 并写工作日志，
     * 但前端此前完全没消费这些字段 —— 用户点下去之前看不到"会覆盖多少条已有产物"，
     * 实测 proto 111 在 26 分钟内对同一画布完整跑了两轮（约 82 万 token）。
     */
    async confirmOverwrite(pageIds, action) {
      if (!['design', 'generate-cases'].includes(action)) return true
      const artifactKey = action === 'design' ? 'page_testpoints_json' : 'page_testcases_json'
      const label = action === 'design' ? '测试点' : '测试用例'
      const hits = []
      for (const id of pageIds) {
        const p = this.pages.find(x => x.id === id)
        if (!p) continue
        const n = this.parseArr(p[artifactKey]).length
        if (n > 0) hits.push({ name: this.canvasLabel(p), n })
      }
      if (!hits.length) return true
      const total = hits.reduce((a, b) => a + b.n, 0)
      const who = hits.length === 1 ? `画布「${hits[0].name}」` : `${hits.length} 个画布`
      try {
        await this.$confirm(
          `${who}已有 ${total} 条${label}，本次是「重新生成」而不是「续跑」，会整批覆盖这些内容。\n\n是否继续？`,
          `将覆盖已有${label}`,
          { type: 'warning', confirmButtonText: '继续重跑', cancelButtonText: '取消' }
        )
        return true
      } catch (e) {
        return false
      }
    },
    async runCanvasStage(action, page) {
      if (this.busy) return
      if (!(await this.ensureRequirementReady(page, action))) {
        if (!Array.isArray(page.id)) this.$message.info('已取消：请先运行「🔧 结构化」')
        return
      }
      const pageIds = Array.isArray(page.id) ? page.id : [page.id]
      // 提交前先问后端实时状态：本地 runningMap/protoRunning 来自 3 秒轮询，
      // 滞后窗口内连点仍会重复起线程（proto 100 的主要浪费来源）。
      // 探测失败（网络抖动）不阻塞，交给后端 409 兜底。
      await this.fetchRunningState()
      // 后端已按画布加锁（PAGE_RUNS）：同一画布在跑时再提交会被 409 拒绝。
      // 这里先本地拦一次，给出「已运行 X 分」的可读提示，并允许确认原线程已死后强制重跑。
      const busyIds = pageIds.filter(id => this.runningMap[id] !== undefined)
      let forceRun = false
      if (busyIds.length || this.protoRunning) {
        let tip
        if (this.protoRunning) {
          // 任务级全量运行会遍历所有画布，此时再跑单画布 = 同一批画布重复处理
          tip = `该任务正在全量生成中（已运行 ${this.fmtElapsed(this.protoRunning.elapsed_sec)}），`
            + '全量运行已经覆盖这些画布，单独再跑只会重复消耗模型额度。'
        } else {
          const names = busyIds.map(id => {
            const p = this.pages.find(x => x.id === id)
            return p ? this.canvasLabel(p) : ('#' + id)
          })
          const maxSec = Math.max(...busyIds.map(id => this.runningMap[id] || 0))
          tip = `${names.join('、')} 正在生成中（已运行 ${this.fmtElapsed(maxSec)}）。`
            + '同一画布并行跑多份不会更快，只会重复消耗模型额度、产物互相覆盖。'
        }
        try {
          await this.$confirm(
            tip + '若确认原线程已中断（如容器重启），可选择强制重跑。',
            '画布正在运行',
            { type: 'warning', confirmButtonText: '强制重跑', cancelButtonText: '知道了' }
          )
          forceRun = true
        } catch (e) {
          return false
        }
      }
      // 再确认"会不会覆盖已有产物"：与上面的"正在运行"是两个不同风险，
      // 用户可能确实想重跑，但必须知道这次不是续跑。
      if (!(await this.confirmOverwrite(pageIds, action))) return false
      this.busy = true
      try {
        await request({
          url: `${this.base()}/${this.protoId}/${action}/`,
          method: 'post',
          data: { page_ids: pageIds, force_run: forceRun },
        })
        // 本地乐观标记：轮询要 3 秒后才回填服务端状态，不等的话这 3 秒内用户还能再点一次
        pageIds.forEach(id => {
          if (this.runningMap[id] === undefined) {
            this.runningPages.push({ page_id: id, action, elapsed_sec: 0 })
          }
        })
        if (!Array.isArray(page.id)) {
          this.$message.success(`已为画布「${this.canvasLabel(page)}」提交${this.stageMeta(page.current_stage, page.stage_status).label}的运行请求`)
        }
        this.startPoll()
        // 返回成功标志：调用方（onFolderBatchAction）据此决定要不要提示"已提交"。
        // 之前这里把异常吞在内部，调用方照样弹"提交成功"，接口其实已经失败 →
        // 同屏出现"提交失败 404"和"提交成功"两条互相矛盾的消息，误导极强。
        return true
      } catch (e) {
        const st = e.response?.status
        const detail = e.response?.data?.detail || e.message
        // 409 = 后端画布锁判定该画布正在运行，文案已含画布名与已运行时长
        this.$message.error((st === 409 ? '未启动：' : '提交失败：') + detail)
        return false
      } finally {
        this.busy = false
      }
    },
    startPoll() {
      this.stopPoll()
      // ⚠️ 2026-11-05（生产事故：MySQL 连接被打满 → 全站 500）：
      // 轮询只在 isRunning 时启用，但 loadDetail() 在 _fullLoaded=true 后会拉**全量**
      // 详情（含逐页用例产物 + 后端 _adopted_entry_keys 全量判重）。
      // 一旦单次请求耗时接近或超过 3 秒，请求就会不断堆积、连接只增不减
      // （实测 152/151，Sleep 150 条但 time>60 仅 1 条 = 高频短命连接）。
      // 改为「上一次请求完成后再排下一次」，避免并发叠加。
      // ⚠️ 必须用世代号（pollGen）：stopPoll 无法取消已 await 中的请求，
      // 组件卸载后 tick 恢复执行时若仍无条件 setTimeout，会重新把轮询挂起来
      // （定时器泄漏 + 卸载后继续打接口）。世代号让旧 tick 直接作废。
      const gen = ++this.pollGen
      const tick = async () => {
        if (gen !== this.pollGen || !this.isRunning) return
        try {
          await this.loadDetail()
        } catch (e) {
          // loadDetail 内部已提示，这里只保证轮询不中断
        }
        if (gen !== this.pollGen || !this.isRunning) return
        this.pollTimer = setTimeout(tick, 3000)
      }
      this.pollTimer = setTimeout(tick, 3000)
    },
    stopPoll() {
      // 递增世代号，使任何在途 tick 的后续 setTimeout 失效
      this.pollGen = (this.pollGen || 0) + 1
      if (this.pollTimer) {
        // startPoll 用的是 setTimeout 链式（避免请求叠加），必须用 clearTimeout
        clearTimeout(this.pollTimer)
        clearInterval(this.pollTimer)
        this.pollTimer = null
      }
    },
    goBack() {
      this.$router.push('/ai-generation/modao-skill')
    },
    goToPipeline() {
      this.$router.push(`/ai-generation/modao-pipeline/${this.protoId}`)
    },
    goToCaseMerge() {
      this.$router.push(`/ai-generation/modao-case-merge/${this.protoId}`)
    },
  },
}
</script>

<style scoped lang="scss">
/* 比对弹窗的三段式分组标题（替换 / 删除 / 新增） */
.cmp-section-title {
  margin: 14px 0 6px;
  font-size: 13px;
  font-weight: 600;
  color: #303133;
  padding-left: 8px;
  border-left: 3px solid #409EFF;
}
/* 读取不完整时「未匹配到」的画布数量提示（不列入待删除） */
.cmp-uncertain-tip {
  margin: 12px 0 4px;
  padding: 8px 10px;
  font-size: 12px;
  line-height: 1.6;
  color: #B88230;
  background: #FDF6EC;
  border: 1px solid #FAECD8;
  border-radius: 4px;
}
.canvas-board {
  padding: 16px 20px 40px;
  .page-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 12px;
    .header-left {
      display: flex;
      align-items: center;
      gap: 12px;
      h2 { margin: 0; font-size: 18px; }
    }
    .proto-title { color: #606266; font-size: 13px; }
  }
  .canvas-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
    gap: 14px;
    margin-top: 8px;
  }
  .canvas-card {
    &.is-failed { border-color: #f56c6c; }
    &.is-active { border-color: #e6a23c; }
    &.is-selected { border-color: #409eff; box-shadow: 0 0 0 2px rgba(64,158,255,.2); }
    .card-thumb {
      position: relative;
      display: block;
      width: 100%;
      height: 160px;
      border-radius: 6px;
      overflow: hidden;
      background: #f5f7fa;
      margin-bottom: 10px;
      cursor: zoom-in;
      :deep(img) { width: 100%; height: 100%; object-fit: contain; display: block; background: #fff; }
      .thumb-error {
        display: flex; align-items: center; justify-content: center;
        height: 100%; color: #c0c4cc; font-size: 12px;
      }
      &.thumb-empty {
        display: flex; align-items: center; justify-content: center;
        color: #c0c4cc; font-size: 12px; cursor: default;
      }
    }
    .card-head {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 8px;
    }
    .card-title { display: flex; flex-direction: column; gap: 2px; }
    .page-no { font-size: 11px; color: #909399; }
    .page-name { font-weight: 600; font-size: 14px; }
    .card-progress { margin: 10px 0 6px; }
    .card-meta { font-size: 12px; color: #909399; }
    .card-error { font-size: 12px; color: #f56c6c; margin: 6px 0; }
    .card-actions { display: flex; gap: 8px; margin-top: 8px; }
  }
  .cases-toolbar {
    display: flex;
    align-items: center;
    gap: 16px;
    margin-bottom: 12px;
    .cases-count { color: #606266; font-size: 13px; }
  }
  .smoke-block { margin-top: 18px; h4 { margin: 0 0 8px; } }
  .canvas-detail {
    .detail-actions { display: flex; gap: 8px; flex-wrap: wrap; margin: 12px 0; }
    .detail-steps { margin: 12px 0 18px; }
    .detail-shot {
      margin-bottom: 14px;
      h5 { margin: 6px 0; color: #409eff; }
      .shot-segs { font-size: 12px; color: #909399; margin-top: 4px; }
    }
    .detail-stage { margin-bottom: 14px; &.stage-current { border: 1px solid #409eff; box-shadow: 0 0 8px rgba(64,158,255,.25); }
      .stage-pre { white-space: pre-wrap; word-break: break-word; max-height: 360px; overflow: auto; background: #fafafa; padding: 10px; border-radius: 6px; font-size: 12px; margin: 0; }
      .sub-block { margin-bottom: 12px; h5 { margin: 6px 0; color: #409eff; } }
    }
  }
  .empty-tip { padding: 40px 0; }

  .folder-filter-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 16px;
    margin-bottom: 16px;
    padding: 12px 16px;
    background: #f5f7fa;
    border-radius: 8px;
    .filter-controls {
      display: flex;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
    }
    .folder-count { color: #606266; font-size: 13px; }
  }

  .folder-groups {
    display: flex;
    flex-direction: column;
    gap: 20px;
  }
  .folder-group {
    border: 1px solid #e4e7ed;
    border-radius: 8px;
    padding: 16px;
    background: #fff;
  }
  .folder-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 12px;
    padding-bottom: 12px;
    border-bottom: 1px solid #ebeef5;
    .folder-title {
      font-size: 14px;
      font-weight: 600;
      color: #303133;
    }
    .folder-actions {
      display: flex;
      gap: 8px;
      align-items: center;
      // Element Plus 会给相邻按钮加 margin-left，与 gap 叠加会把这一行撑破，
      // 导致后面的按钮换行/被裁掉。这里清零，只保留 gap。
      :deep(.el-button + .el-button) {
        margin-left: 0;
      }
    }
    // 「本次将执行 N 个画布」的说明文字：把执行范围写在按钮旁边，
    // 避免用户误以为"点这一块 = 执行这一块画布"。
    .action-scope {
      font-size: 12px;
      color: #606266;
      margin-right: 4px;
      &--muted {
        color: #c0c4cc;
      }
    }
  }
}
</style>
