<script setup lang="ts">
// 统一单色线性图标集：24x24 viewBox，stroke=currentColor，风格一致（类 SF Symbols）
defineProps<{ name: string; size?: number }>()
</script>

<template>
  <svg
    :width="size ?? 20"
    :height="size ?? 20"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    stroke-width="1.8"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
  >
    <template v-if="name === 'dashboard'">
      <!-- 仪表盘：速度计 -->
      <circle cx="12" cy="12" r="9" />
      <path d="M12 12 L15.5 8.5" />
      <path d="M12 3 v2 M21 12 h-2 M12 21 v-2 M3 12 h2" />
    </template>
    <template v-else-if="name === 'grid'">
      <rect v-for="n in 4" :key="n" :x="n % 2 ? 3 : 14" :y="n <= 2 ? 3 : 14" width="7" height="7" rx="1.5" />
    </template>
    <template v-else-if="name === 'list'">
      <path d="M3 5h1m4 0h13M3 12h1m4 0h13M3 19h1m4 0h13" />
    </template>
    <template v-else-if="name === 'key'">
      <!-- 钥匙：iCloud 认证 -->
      <circle cx="8" cy="14" r="4" />
      <path d="M11 11 L20 2 M17 5 l2.5 2.5 M14.5 7.5 L17 10" />
    </template>
    <template v-else-if="name === 'scan'">
      <!-- 循环箭头：扫描 -->
      <path d="M20 12 a8 8 0 1 1 -2.34 -5.66" />
      <path d="M20 3 v4 h-4" />
    </template>
    <template v-else-if="name === 'image'">
      <!-- 图片：资源 -->
      <rect x="3" y="5" width="18" height="14" rx="3" />
      <circle cx="9" cy="10" r="1.6" />
      <path d="M3 16 l5 -4 4 3 4 -3 5 4" />
    </template>
    <template v-else-if="name === 'download'">
      <!-- 下载：任务 -->
      <path d="M12 4 v11" />
      <path d="M7 11 l5 5 5 -5" />
      <path d="M4 19 h16" />
    </template>
    <template v-else-if="name === 'migrate'">
      <!-- 双向箭头：迁移 -->
      <path d="M4 8 h13 M14 5 l3 3 -3 3" />
      <path d="M20 16 H7 M10 13 l-3 3 3 3" />
    </template>
    <template v-else-if="name === 'folder'">
      <!-- 文件夹：目录浏览器 -->
      <path d="M3 7 a2 2 0 0 1 2 -2 h4 l2 2 h8 a2 2 0 0 1 2 2 v8 a2 2 0 0 1 -2 2 H5 a2 2 0 0 1 -2 -2 Z" />
    </template>
    <template v-else-if="name === 'plus'">
      <!-- 加号：新建 -->
      <path d="M12 5 v14 M5 12 h14" />
    </template>
    <template v-else-if="name === 'pencil'">
      <!-- 铅笔：重命名 -->
      <path d="M4 20 l1 -4 L16.5 4.5 a2.12 2.12 0 0 1 3 3 L8 19 Z" />
      <path d="M14.5 6.5 l3 3" />
    </template>
    <template v-else-if="name === 'check'">
      <!-- 对勾：确认 -->
      <path d="M5 13 l4 4 10 -10" />
    </template>
    <template v-else-if="name === 'x'">
      <!-- 叉：取消 -->
      <path d="M6 6 l12 12 M18 6 L6 18" />
    </template>
    <template v-else-if="name === 'verify'">
      <!-- 盾牌对勾：校验 -->
      <path d="M12 3 l7 3 v5 c0 5 -3.5 8 -7 10 c-3.5 -2 -7 -5 -7 -10 V6 Z" />
      <path d="M9 12 l2 2 4 -4" />
    </template>
    <template v-else-if="name === 'sun'">
      <!-- 太阳：切浅色 -->
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2 v2 M12 20 v2 M4 12 H2 M22 12 h-2 M5 5 l1.5 1.5 M17.5 17.5 L19 19 M19 5 l-1.5 1.5 M6.5 17.5 L5 19" />
    </template>
    <template v-else-if="name === 'moon'">
      <!-- 月亮：切深色 -->
      <path d="M20 14.5 A8.5 8.5 0 1 1 9.5 4 a7 7 0 0 0 10.5 10.5" />
    </template>
    <template v-else-if="name === 'logout'">
      <!-- 登出 -->
      <path d="M14 4 h5 a1 1 0 0 1 1 1 v14 a1 1 0 0 1 -1 1 h-5" />
      <path d="M10 8 l-4 4 4 4" />
      <path d="M6 12 h10" />
    </template>
    <template v-else-if="name === 'user'">
      <!-- 用户：账号标识 -->
      <circle cx="12" cy="8.2" r="3.4" />
      <path d="M5 20 a7 7 0 0 1 14 0" />
    </template>
    <template v-else-if="name === 'cloud'">
      <!-- 云：品牌 -->
      <path d="M7 18 a4 4 0 0 1 0 -8 a5.5 5.5 0 0 1 10.6 1.2 A3.6 3.6 0 0 1 17.5 18 Z" />
    </template>
    <template v-else-if="name === 'play'">
      <path d="M8 5 l11 7 -11 7 Z" />
    </template>
    <template v-else-if="name === 'pause'">
      <path d="M8 5 v14 M16 5 v14" />
    </template>
    <template v-else-if="name === 'retry'">
      <path d="M4 12 a8 8 0 1 0 2.34 -5.66" />
      <path d="M4 3 v4 h4" />
    </template>
    <template v-else-if="name === 'shield'">
      <!-- 盾牌：远程访问 -->
      <path d="M12 3 L20 6 V11 C20 16 16.5 19.5 12 21 C7.5 19.5 4 16 4 11 V6 Z" />
    </template>
    <template v-else-if="name === 'tailscale'">
      <!-- Tailscale logo 简化：3×3 点阵，中排实心（黑白简化版） -->
      <g fill="currentColor">
        <circle cx="5" cy="5" r="2.1" opacity="0.32" />
        <circle cx="12" cy="5" r="2.1" opacity="0.32" />
        <circle cx="19" cy="5" r="2.1" opacity="0.32" />
        <circle cx="5" cy="12" r="2.1" />
        <circle cx="12" cy="12" r="2.1" />
        <circle cx="19" cy="12" r="2.1" />
        <circle cx="5" cy="19" r="2.1" opacity="0.32" />
        <circle cx="12" cy="19" r="2.1" opacity="0.32" />
        <circle cx="19" cy="19" r="2.1" opacity="0.32" />
      </g>
    </template>
    <template v-else-if="name === 'telegram'">
      <!-- Telegram 纸飞机 -->
      <path d="M21.5 3.5 L11 13.5" />
      <path d="M21.5 3.5 L15 21 l-4 -7.5 L3.5 9.5 Z" />
    </template>
    <template v-else-if="name === 'info'">
      <!-- 信息：悬停提示 -->
      <circle cx="12" cy="12" r="9" />
      <path d="M12 11 v5" />
      <path d="M12 7.6 v0.2" />
    </template>
    <template v-else-if="name === 'contrast'">
      <!-- 半填充圆：主题跟随系统 -->
      <circle cx="12" cy="12" r="9" />
      <path d="M12 3 a9 9 0 0 1 0 18 Z" fill="currentColor" stroke="none" />
    </template>
    <template v-else-if="name === 'lock'">
      <!-- 挂锁：登录安全（与「校验报告」的盾牌对勾区分） -->
      <rect x="5" y="11" width="14" height="10" rx="2.5" />
      <path d="M8 11 V8 a4 4 0 0 1 8 0 v3" />
      <path d="M12 15 v2.5" />
    </template>
    <template v-else-if="name === 'webhook'">
      <!-- 三个节点由弧线相连：webhook / 通知 -->
      <circle cx="6" cy="17" r="2.6" />
      <circle cx="18" cy="17" r="2.6" />
      <circle cx="12" cy="6" r="2.6" />
      <path d="M13.7 8.2 L16.9 14.6" />
      <path d="M10.3 8.2 L7.1 14.6" />
      <path d="M8.6 17 h6.8" />
    </template>
    <template v-else-if="name === 'send'">
      <!-- 纸飞机：发送测试请求 -->
      <path d="M21 3 L3 10.5 L10 13.5 L13 20.5 Z" />
      <path d="M21 3 L10 13.5" />
    </template>
    <template v-else-if="name === 'trash'">
      <!-- 垃圾桶：删除 -->
      <path d="M4 7 h16" />
      <path d="M9 7 V4.5 h6 V7" />
      <path d="M6 7 l1 13 h10 l1 -13" />
      <path d="M10 11 v5 M14 11 v5" />
    </template>
    <template v-else-if="name === 'eye'">
      <!-- 眼睛（显示密钥） -->
      <path d="M2.5 12 C5 7.5 8.3 5.5 12 5.5 s7 2 9.5 6.5 C19 16.5 15.7 18.5 12 18.5 s-7 -2 -9.5 -6.5 Z" />
      <circle cx="12" cy="12" r="2.8" />
    </template>
    <template v-else-if="name === 'eye-off'">
      <!-- 眼睛划线（隐藏密钥） -->
      <path d="M2.5 12 C5 7.5 8.3 5.5 12 5.5 s7 2 9.5 6.5 C19 16.5 15.7 18.5 12 18.5 s-7 -2 -9.5 -6.5 Z" />
      <circle cx="12" cy="12" r="2.8" />
      <path d="M4 20 L20 4" />
    </template>
    <template v-else>
      <circle cx="12" cy="12" r="9" />
    </template>
  </svg>
</template>
