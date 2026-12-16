// 主题管理：跟随系统（prefers-color-scheme）+ 显式覆盖（localStorage 持久化）。
// mode = 'auto'（默认，实时跟随 macOS/iOS/iPadOS/Windows 系统深浅色）| 'light' | 'dark'。

export type Theme = 'light' | 'dark'
export type ThemeMode = 'auto' | Theme

const STORAGE_KEY = 'icloudx-theme-mode'

const mq = window.matchMedia('(prefers-color-scheme: dark)')

function systemTheme(): Theme {
  return mq.matches ? 'dark' : 'light'
}

function savedMode(): ThemeMode {
  const v = localStorage.getItem(STORAGE_KEY)
  return v === 'light' || v === 'dark' ? v : 'auto'
}

// theme-color：<meta name="theme-color"> 让 iOS/macOS 浏览器 chrome 随主题同步
const THEME_COLOR: Record<Theme, string> = {
  light: '#eef2fb',
  dark: '#0d1117',
}

function applyMeta(theme: Theme): void {
  let meta = document.querySelector('meta[name="theme-color"]')
  if (!meta) {
    meta = document.createElement('meta')
    meta.setAttribute('name', 'theme-color')
    document.head.appendChild(meta)
  }
  meta.setAttribute('content', THEME_COLOR[theme])
}

import { ref } from 'vue'

const mode = ref<ThemeMode>(savedMode())
const theme = ref<Theme>(mode.value === 'auto' ? systemTheme() : mode.value)

function apply(): void {
  theme.value = mode.value === 'auto' ? systemTheme() : mode.value
  document.documentElement.dataset.theme = theme.value
  applyMeta(theme.value)
}

// 系统深浅色变化时实时跟随（auto 模式下）——macOS/iOS/iPadOS 设置切换立即生效
mq.addEventListener('change', () => {
  if (mode.value === 'auto') apply()
})

apply()

export function useTheme() {
  /** 循环切换：auto → light → dark → auto；显式选择才持久化 */
  function cycle(): ThemeMode {
    mode.value = mode.value === 'auto' ? 'light' : mode.value === 'light' ? 'dark' : 'auto'
    if (mode.value === 'auto') localStorage.removeItem(STORAGE_KEY)
    else localStorage.setItem(STORAGE_KEY, mode.value)
    apply()
    return mode.value
  }
  return { mode, theme, cycle }
}
