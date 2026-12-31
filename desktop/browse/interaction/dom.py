"""点击、滚动共用的命中检测，覆盖普通 DOM、开放的 Shadow DOM 和插槽。"""

HIT_TEST = """
  const parent = node => node.assignedSlot || node.parentElement || node.getRootNode().host
  let hit = document.elementFromPoint(x, y)
  while (hit?.shadowRoot) {
    const child = hit.shadowRoot.elementFromPoint(x, y)
    if (!child || child === hit) break
    hit = child
  }
"""
