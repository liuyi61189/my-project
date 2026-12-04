import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import 'element-plus/dist/index.css'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import axios from 'axios'
import { useUserStore } from '@/stores/user'
import { installClickGuard } from '@/utils/clickGuard'

import App from './App.vue'
import router from './router'
import i18n from './locales'
import './assets/css/global.scss'

axios.defaults.xsrfCookieName = 'csrftoken';
axios.defaults.xsrfHeaderName = 'X-CSRFToken';
axios.defaults.withCredentials = true;

const app = createApp(App)

// 全站按钮防重复点击：捕获阶段拦截同一元素 800ms 内的第二次点击（含 v-reclick-guard 指令）
installClickGuard(app)

app.use(createPinia())

const userStore = useUserStore()

async function init() {
  try {
    await userStore.initAuth()
  } catch (error) {
    // 获取用户信息失败，说明未登录，无需处理
  }

  // 注册所有图标
  for (const [key, component] of Object.entries(ElementPlusIconsVue)) {
    app.component(key, component)
  }

  app.use(router)
  app.use(i18n)
  app.use(ElementPlus, {
    locale: zhCn,
  })

  app.mount('#app')
}

init()

