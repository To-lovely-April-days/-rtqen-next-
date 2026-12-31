// 助手在这台电脑上干活：隔一会儿问一次桌面客户端怎么样了，叫它开、关、下载、挑文件夹。浏览器里什么都不问。
import { useCallback, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useClientKnown, useInClient } from '../../lib/rtqen';
import { localDo, localStatus, pollMs } from '../../lib/local';
import type { LocalCmd, LocalState } from '../../lib/local';

/** 看过说明、点过「打开」的人（按账号记在这台电脑上） */
const SEEN_KEY = 'htlab.local.seen';
function seenList(): string[] {
  try { const v: unknown = JSON.parse(localStorage.getItem(SEEN_KEY) ?? '[]'); return Array.isArray(v) ? v.filter((x) => typeof x === 'string') : []; } catch { return []; }
}

export function useLocalHere(userId: string) {
  const inClient = useInClient();
  const known = useClientKnown();
  const qc = useQueryClient();
  const [pending, setPending] = useState<LocalCmd | null>(null);
  const [error, setError] = useState<string | null>(null);
  // 换了人要重新问：开没开、文件夹是按账号记的
  const q = useQuery<LocalState>({
    queryKey: ['local-goose', userId], queryFn: localStatus, enabled: inClient && !!userId, retry: false, staleTime: 0,
    refetchInterval: (x) => pollMs(x.state.data ?? null),
    refetchIntervalInBackground: false, refetchOnWindowFocus: 'always',
  });
  const run = useCallback(async (cmd: LocalCmd) => {
    const key = ['local-goose', userId];
    setPending(cmd); setError(null);
    try {
      const got = await localDo(cmd);
      await qc.cancelQueries({ queryKey: key });      // 正在路上的那次问的是改之前的样子，别让它盖回来
      qc.setQueryData(key, got);
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : '客户端没有回应');
      void qc.invalidateQueries({ queryKey: key });
    } finally { setPending(null); }
  }, [qc, userId]);
  const seen = useCallback(() => seenList().includes(userId), [userId]);
  const markSeen = useCallback(() => {
    try { localStorage.setItem(SEEN_KEY, JSON.stringify([...new Set([...seenList(), userId])])); } catch { /* 存不了：下次再说明一遍 */ }
  }, [userId]);
  // 还没弄清：在不在客户端里还没问到；在的话，助手现在怎么样还没问到第一次（问失败了不算，不能一直拦着）
  const asking = !known || (inClient && !!userId && q.isPending);
  return { inClient, asking, state: q.data ?? null, run, pending, error, clearError: () => setError(null), seen, markSeen };
}
