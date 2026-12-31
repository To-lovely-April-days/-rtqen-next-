// Word 原件画进页面。两处预览（FileView、语料对照预览）都走这里，画出来的东西先收拾干净再放上去。
import type { Options } from 'docx-preview';
import { isSafeLink } from './safe';

/** docx-preview 画出来的东西里，会执行脚本的两样：
 *  - 超链接照抄文件里的地址，javascript: 的点了就在本系统里执行；
 *  - 文件里嵌的整段网页（altChunk）放进一个没隔离的小框，不用点，一打开就执行。
 *  一定要在放进页面之前做：小框一放上去就开始加载了。 */
export function cleanDocx(root: ParentNode): void {
  root.querySelectorAll('*').forEach((el) => {
    for (const a of Array.from(el.attributes)) if (/^on/i.test(a.name)) el.removeAttribute(a.name);
  });
  root.querySelectorAll('a').forEach((a) => {
    const to = a.getAttribute('href');
    if (to != null && !isSafeLink(to)) a.removeAttribute('href');
  });
  // sandbox 留空：版面照样显示，里面的脚本、表单、弹窗都不许
  root.querySelectorAll('iframe').forEach((f) => { f.setAttribute('sandbox', ''); });
}

/** 把 docx 渲染进指定容器。新的一版画好再整体替换，切换时不白一下。 */
export async function renderDocxInto(blob: Blob, el: HTMLElement, options: Partial<Options>) {
  const { renderAsync } = await import('docx-preview');
  const stage = document.createElement('div');
  await renderAsync(blob, stage, undefined, { className: 'docx', inWrapper: true, breakPages: true, renderHeaders: true, renderFooters: true, ...options });
  cleanDocx(stage);
  el.replaceChildren(...Array.from(stage.childNodes));
}
