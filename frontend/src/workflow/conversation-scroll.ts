export function followingAfterScroll(previous: boolean, lastTop: number, top: number, distance: number) {
  if (top === lastTop) return previous;
  if (top < lastTop) return false;
  return distance <= 40;
}

export function showJumpToLatest(distance: number) {
  return distance > 120;
}
