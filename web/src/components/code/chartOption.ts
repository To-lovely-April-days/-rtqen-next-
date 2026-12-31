// 模型写的图表配置：是纯 JSON，没有函数，但 ECharts 会把其中几处字符串当 HTML 放进页面、把链接直接打开：
//   提示框的 formatter（鼠标移上去就放进页面）、提示框箭头用的颜色、工具栏「数据视图」的标题和按钮字、标题和色块上的 link。
// 这几处过一遍；图标、背景里指向这台电脑自己的图片地址也去掉（见 lib/localUrl.ts）；别的原样。
import { isLoopbackUrl } from '../../lib/localUrl';
import { cleanHtml, isSafeLink } from '../../lib/safe';

export function safeChartOption(value: unknown, base: string, path: string[] = []): unknown {
  const key = path[path.length - 1] ?? '';
  if (Array.isArray(value)) return value.map((v) => safeChartOption(v, base, path)).filter((v) => v !== undefined);
  if (value && typeof value === 'object') {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value)) {
      if (/^(sub)?link$/i.test(k) && !(typeof v === 'string' && isSafeLink(v))) continue;
      out[k] = safeChartOption(v, base, [...path, k]);
    }
    return out;
  }
  if (typeof value !== 'string') return value;
  if (/^\s*(image:\/\/|https?:|[\\/]{2})/i.test(value) && isLoopbackUrl(value.replace(/^\s*image:\/\//i, ''), base)) return undefined;
  // 颜色、线宽会拼进提示框箭头的 style 属性里：正经的颜色里没有引号和尖括号
  if (/colou?r$|width$/i.test(key) && /["'<>]/.test(value)) return undefined;
  if (value.includes('<') && path.some((k) => k === 'tooltip' || k === 'toolbox')) return cleanHtml(value);
  return value;
}
