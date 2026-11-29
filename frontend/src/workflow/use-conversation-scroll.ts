import { useCallback, useLayoutEffect, useRef, useState } from "react";

import { followingAfterScroll, showJumpToLatest } from "./conversation-scroll";

interface ConversationUpdate {
  id: string;
  revision: string;
}

function readingPosition(element: HTMLDivElement, list: HTMLOListElement) {
  const top = element.scrollTop;
  for (const row of list.children) {
    if (row instanceof HTMLElement && row.dataset.conversationId && row.offsetTop + row.offsetHeight > top) {
      return { id: row.dataset.conversationId, offset: row.offsetTop - top };
    }
  }
  return null;
}

export function useConversationScroll(updates: ConversationUpdate[]) {
  const viewport = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLOListElement>(null);
  const following = useRef(true);
  const lastTop = useRef(0);
  const seen = useRef(new Map<string, string>());
  const unread = useRef(new Set<string>());
  const reading = useRef<ReturnType<typeof readingPosition>>(null);
  const [controls, setControls] = useState({ showJump: false, unreadCount: 0 });

  const syncControls = useCallback(() => {
    const element = viewport.current;
    if (!element) return;
    const showJump = showJumpToLatest(element.scrollHeight - element.clientHeight - element.scrollTop);
    const unreadCount = unread.current.size;
    setControls((previous) => previous.showJump === showJump && previous.unreadCount === unreadCount
      ? previous : { showJump, unreadCount });
  }, []);

  const jumpToLatest = useCallback(() => {
    const element = viewport.current;
    if (!element) return;
    element.scrollTop = element.scrollHeight;
    lastTop.current = element.scrollTop;
    following.current = true;
    reading.current = null;
    unread.current.clear();
    syncControls();
  }, [syncControls]);

  const preserveReadingPosition = useCallback(() => {
    const element = viewport.current;
    const list = content.current;
    const anchor = reading.current;
    if (!element || !list || !anchor) return;
    const row = Array.from(list.children).find((child): child is HTMLElement =>
      child instanceof HTMLElement && child.dataset.conversationId === anchor.id,
    );
    if (row) {
      element.scrollTop = row.offsetTop - anchor.offset;
      lastTop.current = element.scrollTop;
    } else {
      reading.current = readingPosition(element, list);
    }
  }, []);

  function handleScroll() {
    const element = viewport.current;
    if (!element) return;
    const { scrollTop, scrollHeight, clientHeight } = element;
    following.current = followingAfterScroll(following.current, lastTop.current, scrollTop, scrollHeight - clientHeight - scrollTop);
    lastTop.current = scrollTop;
    if (following.current) {
      reading.current = null;
      unread.current.clear();
    } else if (content.current) {
      reading.current = readingPosition(element, content.current);
    }
    syncControls();
  }

  useLayoutEffect(() => {
    const prior = seen.current;
    seen.current = new Map(updates.map(({ id, revision }) => [id, revision]));
    if (following.current) jumpToLatest();
    else {
      preserveReadingPosition();
      for (const { id, revision } of updates) {
        if (prior.get(id) !== revision) unread.current.add(id);
      }
      syncControls();
    }
  }, [jumpToLatest, preserveReadingPosition, syncControls, updates]);

  useLayoutEffect(() => {
    const scroller = viewport.current;
    const list = content.current;
    if (!scroller || !list || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (following.current) jumpToLatest();
      else {
        preserveReadingPosition();
        syncControls();
      }
    });
    observer.observe(scroller);
    observer.observe(list);
    return () => observer.disconnect();
  }, [jumpToLatest, preserveReadingPosition, syncControls]);

  return { viewport, content, handleScroll, jumpToLatest, ...controls };
}
