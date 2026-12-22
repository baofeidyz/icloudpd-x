import { describe, expect, it } from 'vitest'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import ScanDetailsPanel from './ScanDetailsPanel.vue'

// 服务端渲染只看模板输出（onMounted 不执行，不发请求、不连 SSE）：验证「最近扫描」空状态措辞。
// 测试环境无存储的语言设置，i18n 回退到浏览器语言（en），故断言英文文案。
async function html(props: Record<string, unknown>): Promise<string> {
  const app = createSSRApp(ScanDetailsPanel, props)
  return renderToString(app)
}

describe('ScanDetailsPanel 最近扫描空状态', () => {
  it('扫描进行中（父级 active）不提示「尚无扫描记录」', async () => {
    const out = await html({ active: true })
    expect(out).toContain('A scan is running')
    expect(out).not.toContain('No scan records yet')
  })

  it('空闲时保持原有「尚无扫描记录」提示', async () => {
    const out = await html({ active: false })
    expect(out).toContain('No scan records yet')
    expect(out).not.toContain('A scan is running')
  })
})
