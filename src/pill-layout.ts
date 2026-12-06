import type { ISettingRegistry } from '@jupyterlab/settingregistry';

import { LabIcon } from '@jupyterlab/ui-components';

import type { Signal } from '@lumino/signaling';

import { Widget } from '@lumino/widgets';

/** The 8 px gap the pill keeps to each neighbouring item and the snap distance. */
export const SNAP_PX = 8;
/** During a drag, the edge-to-edge distance from a neighbour at which the pill snaps to the gap. */
export const MAGNET_PX = 24;
/** The gap between packed items on one side of the pill. */
export const ITEM_GAP = 4;
/** How long the pointer rests on the pill before the handle shows. */
export const HOVER_MS = 600;
/** How long the pill keeps its handle after the pointer leaves. */
export const HIDE_MS = 120;
/** The crossed item's bounce into the freed space. */
export const BOUNCE = 'left 220ms cubic-bezier(.34, 1.56, .64, 1)';

const HANDLE_LABEL = 'Drag the audio pill';

const GRIP_SVG = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 12" fill="currentColor">
  <circle cx="2" cy="1.5" r="1.2"/>
  <circle cx="6" cy="1.5" r="1.2"/>
  <circle cx="2" cy="6" r="1.2"/>
  <circle cx="6" cy="6" r="1.2"/>
  <circle cx="2" cy="10.5" r="1.2"/>
  <circle cx="6" cy="10.5" r="1.2"/>
</svg>`;

const gripIcon = new LabIcon({ name: 'audio:grip', svgstr: GRIP_SVG });

/** The packed width of the `slot` items that sit left of the pill, 4 px apart. */
export function leftWidth(widths: number[], slot: number): number {
  let sum = 0;
  for (let i = 0; i < slot; i++) {
    sum += widths[i] + (i > 0 ? ITEM_GAP : 0);
  }
  return sum;
}

/** The packed width of the items from `slot` on that sit right of the pill, 4 px apart. */
export function rightWidth(widths: number[], slot: number): number {
  let sum = 0;
  for (let i = slot; i < widths.length; i++) {
    sum += widths[i] + (i > slot ? ITEM_GAP : 0);
  }
  return sum;
}

/** How many items fit left of the pill at x, keeping the 8 px gap to the last one. */
export function slotFit(widths: number[], x: number): number {
  let slot = 0;
  while (slot < widths.length && leftWidth(widths, slot + 1) + SNAP_PX <= x) {
    slot++;
  }
  return slot;
}

/** The x range that keeps the pill 8 px from the items on both sides of the slot. */
export function bounds(
  widths: number[],
  slot: number,
  room: number,
  pillWidth: number
): { min: number; max: number } {
  const min = slot > 0 ? leftWidth(widths, slot) + SNAP_PX : 0;
  let max = room - SNAP_PX - rightWidth(widths, slot) - SNAP_PX - pillWidth;
  if (max < min) {
    max = min;
  }
  return { min, max };
}

/** True when every visible item and the pill fit the panel with the 8 px gap. */
export function fits(
  widths: number[],
  room: number,
  pillWidth: number
): boolean {
  return leftWidth(widths, widths.length) + SNAP_PX + pillWidth <= room;
}

/**
 * The x a laid-out pill holds at `slot`: the bound it was clamped to, or its own x when
 * a neighbour's push has not carried it past a bound.
 */
export function held(
  widths: number[],
  slot: number,
  px: number,
  room: number,
  pillWidth: number,
  clamp: 'min' | 'max' | null
): number {
  const range = bounds(widths, slot, room, pillWidth);
  if (clamp === 'min') {
    return range.min;
  }
  if (clamp === 'max') {
    return range.max;
  }
  return Math.min(range.max, Math.max(range.min, px));
}

/**
 * The pill's x and the item slot it implies: clamp into the slot's range, re-fit the
 * slot once, snap to the nearer 8 px gap when within `snap` px of it (the right end wins
 * an exact tie), and keep the pill inside the panel.
 */
export function place(
  widths: number[],
  px: number,
  room: number,
  pillWidth: number,
  snap = SNAP_PX
): { x: number; slot: number } {
  let slot = slotFit(widths, px);
  let range = bounds(widths, slot, room, pillWidth);
  let x = Math.min(range.max, Math.max(0, px));
  const fit = slotFit(widths, x);
  if (fit !== slot) {
    slot = fit;
    range = bounds(widths, slot, room, pillWidth);
    x = Math.min(range.max, Math.max(0, x));
  }
  const toMin = range.min > 0 ? Math.abs(x - range.min) : Infinity;
  const toMax = Math.abs(x - range.max);
  if (toMax <= snap && toMax <= toMin) {
    x = range.max;
  } else if (toMin <= snap) {
    x = range.min;
  }
  return { x: Math.min(room - pillWidth, Math.max(0, x)), slot };
}

/**
 * The free-x track of the status bar's left panel (ACC-CTRL-113..129). The pill keeps
 * its DOM place in the panel; this class positions the pill and every visible sibling
 * inline: the items left of the pill pack from the start, the items right of it follow
 * at the 8 px gap, and the crossed item bounces into the freed space. A 600 ms hover
 * shows the drag handle, a drop saves the rendered x as the `pillX` user setting, and
 * dispose restores every inline property it wrote.
 */
export class PillDrag {
  constructor(pill: Widget, activeStateChanged?: Signal<unknown, void>) {
    this._pill = pill;
    this._activeStateChanged = activeStateChanged ?? null;
    this._panel = pill.node.parentElement;
    pill.disposed.connect(() => {
      this.dispose();
    });
  }

  /** Takes over the panel and lays the bar out; a saved x is read from `settings`. */
  start(settings?: ISettingRegistry.ISettings): void {
    if (this._started || this._disposed || !this._panel) {
      return;
    }
    this._started = true;
    this._settings = settings ?? null;
    const saved = settings?.get('pillX').composite;
    if (typeof saved === 'number' && Number.isFinite(saved)) {
      this._desiredX = saved;
    }

    this._takeOver();

    const handle = document.createElement('button');
    handle.className = 'jp-Audio-handle';
    handle.type = 'button';
    handle.tabIndex = -1;
    handle.setAttribute('aria-label', HANDLE_LABEL);
    gripIcon.element({ container: handle });
    handle.addEventListener('pointerdown', this._onHandleDown);
    // A click on the handle is a drag affordance, never a pill control.
    handle.addEventListener('click', this._onHandleClick);
    this._handle = handle;
    this._pill.node.appendChild(handle);

    this._pill.node.addEventListener('pointerenter', this._onEnter);
    this._pill.node.addEventListener('pointerleave', this._onLeave);
    this._mutationObserver = new MutationObserver(this._sync);
    this._mutationObserver.observe(this._panel, {
      childList: true,
      attributes: true,
      attributeFilter: ['class'],
      subtree: true
    });
    if (typeof ResizeObserver !== 'undefined') {
      this._resizeObserver = new ResizeObserver(() => this._layout(false));
      this._resizeObserver.observe(this._panel);
    }
    this._observeChildren();
    window.addEventListener('resize', this._onResize);
    this._layout(false);
  }

  /** Stops observing, removes the handle and restores every inline property written. */
  dispose(): void {
    if (this._disposed) {
      return;
    }
    this._disposed = true;
    this._clearTimers();
    this._mutationObserver?.disconnect();
    this._mutationObserver = null;
    this._resizeObserver?.disconnect();
    this._resizeObserver = null;
    this._observed.clear();
    window.removeEventListener('resize', this._onResize);
    window.removeEventListener('pointermove', this._onDragMove);
    window.removeEventListener('pointerup', this._onDragEnd);
    window.removeEventListener('pointercancel', this._onDragEnd);
    this._pill.node.removeEventListener('pointerenter', this._onEnter);
    this._pill.node.removeEventListener('pointerleave', this._onLeave);
    if (this._handle) {
      this._handle.removeEventListener('pointerdown', this._onHandleDown);
      this._handle.removeEventListener('click', this._onHandleClick);
      this._handle.remove();
      this._handle = null;
    }
    this._pill.node.classList.remove('jp-mod-handle');
    this._pill.node.classList.remove('jp-mod-dragging');
    this._restoreAll();
  }

  /** Restores every written property and leaves the bar in the statusbar's own flow. */
  private _fallbackToFlow(): void {
    this._fallback = true;
    this._slot = -1;
    this._clamp = null;
    this._clearTimers();
    this._endDrag();
    // A no-op classList.remove still queues a class mutation in the browser, which
    // re-enters _sync and _layout; in the over-full fallback that is an endless loop.
    if (this._pill.node.classList.contains('jp-mod-handle')) {
      this._pill.node.classList.remove('jp-mod-handle');
    }
    this._restoreAll();
    // The left panel is a flex row in flow: first place keeps the pill and its controls
    // visible when the over-full items would otherwise carry it past the viewport.
    this._write(this._pill.node, 'order', '-1');
  }

  /** Gives the left panel the bar's free space, the width the packed layout is measured on. */
  private _takeOver(): void {
    if (!this._panel) {
      return;
    }
    this._write(this._panel, 'flex', '1 1 0%');
    this._write(this._panel, 'min-width', '0');
    this._write(this._panel, 'align-self', 'stretch');
  }

  /** Ends a drag in progress without saving, for the fallback or dispose. */
  private _endDrag(): void {
    if (!this._dragging) {
      return;
    }
    this._dragging = false;
    window.removeEventListener('pointermove', this._onDragMove);
    window.removeEventListener('pointerup', this._onDragEnd);
    window.removeEventListener('pointercancel', this._onDragEnd);
    this._pill.node.classList.remove('jp-mod-dragging');
    this._restore(this._pill.node, 'z-index');
  }

  /** Restores every property written since the snapshot, then drops the snapshot. */
  private _restoreAll(): void {
    for (const [el, properties] of this._snapshots) {
      for (const [property, value] of properties) {
        if (value === '') {
          el.style.removeProperty(property);
        } else {
          el.style.setProperty(property, value);
        }
      }
    }
    this._snapshots.clear();
  }

  private _onEnter = (): void => {
    if (this._fallback) {
      return;
    }
    this._clearTimers();
    this._showTimer = window.setTimeout(() => {
      this._showTimer = null;
      this._pill.node.classList.add('jp-mod-handle');
    }, HOVER_MS);
  };

  private _onLeave = (): void => {
    if (this._showTimer !== null) {
      window.clearTimeout(this._showTimer);
      this._showTimer = null;
    }
    if (this._dragging) {
      return;
    }
    if (this._hideTimer !== null) {
      window.clearTimeout(this._hideTimer);
    }
    this._hideTimer = window.setTimeout(() => {
      this._hideTimer = null;
      this._pill.node.classList.remove('jp-mod-handle');
    }, HIDE_MS);
  };

  private _onHandleDown = (ev: PointerEvent): void => {
    if (this._fallback || ev.button !== 0) {
      return;
    }
    ev.preventDefault();
    ev.stopPropagation();
    this._clearTimers();
    this._dragging = true;
    this._pill.node.classList.add('jp-mod-handle');
    this._pill.node.classList.add('jp-mod-dragging');
    this._write(this._pill.node, 'z-index', '1');
    this._dragStartX = ev.clientX;
    this._dragStartPill = this._renderedX;
    try {
      this._handle?.setPointerCapture(ev.pointerId);
    } catch {
      // jsdom and browsers without pointer capture use the window listeners below.
    }
    window.addEventListener('pointermove', this._onDragMove);
    window.addEventListener('pointerup', this._onDragEnd);
    window.addEventListener('pointercancel', this._onDragEnd);
  };

  private _onHandleClick = (ev: Event): void => {
    ev.stopPropagation();
  };

  private _onDragMove = (ev: PointerEvent): void => {
    this._desiredX = this._dragStartPill + (ev.clientX - this._dragStartX);
    this._layout(true);
  };

  private _onDragEnd = (): void => {
    if (!this._dragging) {
      return;
    }
    this._dragging = false;
    window.removeEventListener('pointermove', this._onDragMove);
    window.removeEventListener('pointerup', this._onDragEnd);
    window.removeEventListener('pointercancel', this._onDragEnd);
    this._pill.node.classList.remove('jp-mod-dragging');
    this._restore(this._pill.node, 'z-index');
    for (const el of this._items()) {
      this._write(el, 'transition', '');
    }
    this._desiredX = this._renderedX;
    this._settings
      ?.set('pillX', Math.round(this._renderedX))
      .catch(console.error);
    if (!this._pill.node.matches(':hover')) {
      this._pill.node.classList.remove('jp-mod-handle');
    }
  };

  private _onResize = (): void => {
    this._layout(false);
    // Re-apply the platform's priority-0 narrow-window hide on every resize.
    this._activeStateChanged?.emit();
  };

  private _sync = (): void => {
    if (this._disposed) {
      return;
    }
    this._observeChildren();
    this._layout(false);
  };

  /** Keeps the ResizeObserver on the panel's current children. */
  private _observeChildren(): void {
    if (!this._resizeObserver || !this._panel) {
      return;
    }
    const children = new Set<Element>(Array.from(this._panel.children));
    for (const el of this._observed) {
      if (!children.has(el)) {
        this._resizeObserver.unobserve(el);
        this._observed.delete(el);
      }
    }
    for (const el of children) {
      if (!this._observed.has(el)) {
        this._resizeObserver.observe(el);
        this._observed.add(el);
      }
    }
  }

  private _layout(animate: boolean): void {
    if (this._disposed || !this._panel) {
      return;
    }
    const pillEl = this._pill.node;
    if (pillEl.offsetWidth === 0) {
      // While the pill is hidden, the bar returns to the statusbar's own flow layout.
      this._restoreAll();
      return;
    }
    // Grow the panel first: in flow it is sized to its content, so only the takeover width
    // measures the room the packed layout would have (ACC-CTRL-128).
    this._takeOver();
    const room = this._panel.clientWidth;
    const items = this._items();
    // Measure natural widths out of the flow: there the items and the pill cannot be
    // flex-shrunk, so a restored flow that renders them narrow does not read as fitting
    // and take the layout back (ACC-CTRL-128). The layout writes the same properties
    // when it stays on.
    for (const el of items) {
      this._write(el, 'position', 'absolute');
    }
    this._write(pillEl, 'position', 'absolute');
    const widths = items.map(el => el.offsetWidth);
    const pillWidth = pillEl.offsetWidth;
    if (room === 0 || !fits(widths, room, pillWidth)) {
      this._fallbackToFlow();
      return;
    }
    this._fallback = false;
    const px = this._desiredX ?? this._defaultX(items, widths);
    const sameItems =
      items.length === this._shownItems.length &&
      items.every((el, i) => el === this._shownItems[i]);
    let x: number;
    let slot: number;
    if (animate || !sameItems || this._slot < 0) {
      // A drag snaps from MAGNET_PX edge to edge: the bound already sits SNAP_PX away.
      ({ x, slot } = place(
        widths,
        px,
        room,
        pillWidth,
        animate ? MAGNET_PX - SNAP_PX : SNAP_PX
      ));
      const range = bounds(widths, slot, room, pillWidth);
      // During a drag (animate) a bound the pill sits at is remembered; otherwise only
      // when the desired x was inside the slot's range and the placement kept it within
      // SNAP_PX (a snap). A room clamp of an out-of-bounds saved x is not a chosen bound.
      const inside = px >= range.min && px <= range.max;
      const snapped = animate || (inside && Math.abs(px - x) <= SNAP_PX);
      this._clamp = snapped
        ? Math.abs(x - range.min) < 0.5
          ? 'min'
          : Math.abs(x - range.max) < 0.5
            ? 'max'
            : null
        : null;
    } else {
      // A pure width change keeps every item on its side: the pill follows the bound it
      // was snapped to, is pushed by a grown left neighbour, and returns to its own x.
      slot = this._slot;
      x = held(widths, slot, px, room, pillWidth, this._clamp);
      x = Math.min(room - pillWidth, Math.max(0, x));
    }
    this._shownItems = items;
    const height = this._panel.clientHeight;

    for (const el of items) {
      this._write(el, 'transition', '');
    }
    let changed: HTMLElement | null = null;
    let oldLeft = 0;
    if (animate && this._slot >= 0 && slot !== this._slot) {
      changed = items[Math.min(slot, this._slot)] ?? null;
      if (changed) {
        oldLeft = parseFloat(changed.style.left) || 0;
      }
    }

    const targets: number[] = [];
    let lx = 0;
    for (let i = 0; i < slot; i++) {
      targets[i] = lx;
      this._place(items[i], lx, height);
      lx += widths[i] + ITEM_GAP;
    }
    let rx = x + pillWidth + SNAP_PX;
    for (let j = slot; j < items.length; j++) {
      targets[j] = rx;
      this._place(items[j], rx, height);
      rx += widths[j] + ITEM_GAP;
    }
    this._place(pillEl, x, height);

    if (changed) {
      const target = targets[items.indexOf(changed)];
      if (Math.abs(target - oldLeft) > 0.5) {
        this._write(changed, 'transition', 'none');
        this._write(changed, 'left', `${oldLeft}px`);
        void changed.offsetWidth;
        this._write(changed, 'transition', BOUNCE);
        this._write(changed, 'left', `${target}px`);
      }
    }
    this._renderedX = x;
    this._slot = slot;
  }

  private _place(el: HTMLElement, left: number, panelHeight: number): void {
    this._write(el, 'position', 'absolute');
    this._write(el, 'margin', '0');
    this._write(el, 'left', `${left}px`);
    this._write(
      el,
      'top',
      `${Math.max(0, (panelHeight - el.offsetHeight) / 2)}px`
    );
  }

  /** The panel's visible direct children other than the pill. */
  private _items(): HTMLElement[] {
    if (!this._panel) {
      return [];
    }
    return Array.from(this._panel.children).filter(
      (el): el is HTMLElement =>
        el !== this._pill.node && (el as HTMLElement).offsetWidth > 0
    );
  }

  /** The pill's current flow position: the packed items before it plus the 8 px gap. */
  private _defaultX(items: HTMLElement[], widths: number[]): number {
    let before = 0;
    while (
      before < items.length &&
      (items[before].compareDocumentPosition(this._pill.node) &
        Node.DOCUMENT_POSITION_FOLLOWING) !==
        0
    ) {
      before++;
    }
    return leftWidth(widths, before) + SNAP_PX;
  }

  private _clearTimers(): void {
    if (this._showTimer !== null) {
      window.clearTimeout(this._showTimer);
      this._showTimer = null;
    }
    if (this._hideTimer !== null) {
      window.clearTimeout(this._hideTimer);
      this._hideTimer = null;
    }
  }

  /** Writes an inline property, recording its original value on the first write. */
  private _write(el: HTMLElement, property: string, value: string): void {
    let properties = this._snapshots.get(el);
    if (!properties) {
      properties = new Map();
      this._snapshots.set(el, properties);
    }
    if (!properties.has(property)) {
      properties.set(property, el.style.getPropertyValue(property));
    }
    el.style.setProperty(property, value);
  }

  private _restore(el: HTMLElement, property: string): void {
    const value = this._snapshots.get(el)?.get(property);
    if (value === undefined) {
      return;
    }
    if (value === '') {
      el.style.removeProperty(property);
    } else {
      el.style.setProperty(property, value);
    }
  }

  private _pill: Widget;
  private _panel: HTMLElement | null;
  private _activeStateChanged: Signal<unknown, void> | null;
  private _settings: ISettingRegistry.ISettings | null = null;
  private _handle: HTMLButtonElement | null = null;
  private _mutationObserver: MutationObserver | null = null;
  private _resizeObserver: ResizeObserver | null = null;
  private _observed = new Set<Element>();
  private _snapshots = new Map<HTMLElement, Map<string, string>>();
  private _shownItems: HTMLElement[] = [];
  private _started = false;
  private _disposed = false;
  private _fallback = false;
  private _dragging = false;
  private _desiredX: number | null = null;
  private _renderedX = 0;
  private _slot = -1;
  private _clamp: 'min' | 'max' | null = null;
  private _dragStartX = 0;
  private _dragStartPill = 0;
  private _showTimer: number | null = null;
  private _hideTimer: number | null = null;
}
