// 页面上的时间一律按北京时间显示，不管这台电脑设的是哪个时区。
// 后端给的时间没写时区的按 UTC 算；只有日期的（2026-12-31）原样显示，不挪时区。

const PLAIN = /^\d{4}-\d{2}-\d{2}$/;

/** 时间串 → Date；空的、看不懂的是 null。 */
export function parseTime(iso: string | null | undefined): Date | null {
  const s = (iso ?? '').trim().replace(' ', 'T');
  if (!s) return null;
  const zoned = PLAIN.test(s) || /(?:Z|[+-]\d{2}:?\d{2})$/i.test(s);
  const d = new Date(zoned ? s : s + 'Z');
  return Number.isNaN(d.getTime()) ? null : d;
}

/** 北京时间的「2026-12-31T08:05」。没有夏令时，固定加 8 小时。 */
const beijing = (d: Date) => new Date(d.getTime() + 8 * 3600_000).toISOString();

/** 2026-12-31 08:05；空的给空串，看不懂的原样给回去。 */
export function formatDateTime(iso: string | null | undefined): string {
  if (iso && PLAIN.test(iso.trim())) return iso.trim();
  const d = parseTime(iso);
  return d ? beijing(d).slice(0, 16).replace('T', ' ') : iso ?? '';
}

/** 2026-12-31 */
export function formatDate(iso: string | null | undefined): string {
  if (iso && PLAIN.test(iso.trim())) return iso.trim();
  const d = parseTime(iso);
  return d ? beijing(d).slice(0, 10) : iso ?? '';
}

/** 08:05；只有日期的没有钟点，给空串。 */
export function formatTime(iso: string | null | undefined): string {
  if (iso && PLAIN.test(iso.trim())) return '';
  const d = parseTime(iso);
  return d ? beijing(d).slice(11, 16) : iso ?? '';
}

/** 2026-12-31 08:05:09 */
export function formatSeconds(iso: string | null | undefined): string {
  const d = parseTime(iso);
  return d ? beijing(d).slice(0, 19).replace('T', ' ') : iso ?? '';
}

/** 12-31；sep 换成「/」就是 12/31。只有日期的不挪时区。 */
export function formatMonthDay(iso: string | null | undefined, sep = '-'): string {
  return formatDate(iso).slice(5, 10).replace('-', sep);
}

/** 12-31 08:05 */
export function formatShort(iso: string | null | undefined, sep = '-'): string {
  return `${formatMonthDay(iso, sep)} ${formatTime(iso)}`.trim();
}

/** 北京时间的今天：2026-12-31 */
export const today = (): string => beijing(new Date()).slice(0, 10);

/** 日期加减几天，都是「2026-12-31」这样的日期，和时区无关。 */
export const addDays = (day: string, n: number): string =>
  new Date(Date.parse(`${day}T00:00:00Z`) + n * 86_400_000).toISOString().slice(0, 10);

/** 这个日期是星期几：0 是周日。 */
export const weekday = (day: string): number => new Date(`${day}T00:00:00Z`).getUTCDay();

/** 离今天几天（按北京时间的日子算，不是满 24 小时）：0 今天，1 昨天。 */
export const daysAgo = (iso: string): number =>
  Math.round((Date.parse(`${today()}T00:00:00Z`) - Date.parse(`${formatDate(iso)}T00:00:00Z`)) / 86_400_000);

/** 今天 08:05 / 昨天 08:05，再早的由 older 决定怎么写。 */
export function relativeTime(iso: string | null | undefined, older: (iso: string) => string): string {
  if (!iso || !parseTime(iso)) return '';
  const n = daysAgo(iso);
  return n === 0 ? `今天 ${formatTime(iso)}` : n === 1 ? `昨天 ${formatTime(iso)}` : older(iso);
}

/** 12 月 31 日；gap 给空串就是「12月31日」。 */
export function formatCnDay(iso: string | null | undefined, gap = ' '): string {
  const [, m, d] = formatDate(iso).split('-');
  return d ? `${+m}${gap}月${gap}${+d}${gap}日` : '';
}
