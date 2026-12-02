/** Keep keyboard navigation inside the picker, even when the page can scroll. */
export function revealOption(scroller: HTMLElement, option: HTMLElement) {
  const viewport = scroller.getBoundingClientRect();
  const bounds = option.getBoundingClientRect();
  const scale = viewport.height / scroller.offsetHeight;
  if (!scale) return;
  const top = viewport.top + scroller.clientTop * scale;
  const bottom = top + scroller.clientHeight * scale;
  if (bounds.top < top) scroller.scrollTop -= (top - bounds.top) / scale;
  else if (bounds.bottom > bottom) scroller.scrollTop += (bounds.bottom - bottom) / scale;
}
