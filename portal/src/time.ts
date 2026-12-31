// 页面上的时间一律按北京时间显示，不管手机设的是哪个时区。服务器给的是 UTC。
// （内网那边也有一份差不多的，两套页面不共用代码，所以这里自己写一份。）

/** 2026-12-31 08:05。没写时区的按 UTC 算；中国没有夏令时，固定加 8 小时；看不懂的原样给回去。 */
export function beijingTime(iso: string): string {
  const d = new Date(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(iso) ? iso : iso + 'Z');
  return Number.isNaN(d.getTime()) ? iso : new Date(d.getTime() + 8 * 3600_000).toISOString().slice(0, 16).replace('T', ' ');
}
