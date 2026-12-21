/** Preserve the screen reader's page position without selecting the title's text. */
export function focusPageHeading(node: HTMLElement) {
  const clear = () => {
    const selection = window.getSelection();
    if (!selection?.anchorNode || !node.contains(selection.anchorNode)) return;
    try { selection.removeAllRanges(); } catch { /* Some browsers reject edits during selectionchange. */ }
  };
  node.focus({ preventScroll: true });
  clear();
  const frame = requestAnimationFrame(clear);
  document.addEventListener('selectionchange', clear);
  return () => {
    cancelAnimationFrame(frame);
    document.removeEventListener('selectionchange', clear);
  };
}
