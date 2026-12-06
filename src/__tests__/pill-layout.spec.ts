import type { ISettingRegistry } from '@jupyterlab/settingregistry';

import { Widget } from '@lumino/widgets';

import {
  BOUNCE,
  HIDE_MS,
  HOVER_MS,
  PillDrag,
  bounds,
  fits,
  held,
  leftWidth,
  place,
  rightWidth,
  slotFit
} from '../pill-layout';

// ui-components pulls ESM-only @jupyter/react-components, which Jest cannot load.
jest.mock('@jupyterlab/ui-components', () => ({
  LabIcon: class {
    element({ container }: { container: HTMLElement }): HTMLElement {
      container.appendChild(
        document.createElementNS('http://www.w3.org/2000/svg', 'svg')
      );
      return container;
    }
  }
}));

const PILL_WIDTH = 139;
const PANEL_WIDTH = 800;

let panel: HTMLDivElement;
let pill: Widget;
let drag: PillDrag | null;

/** jsdom lays nothing out: every box the controller reads is stubbed per element. */
function setSize(el: HTMLElement, width: number, height = 24): void {
  for (const [property, value] of [
    ['offsetWidth', width],
    ['offsetHeight', height],
    ['clientWidth', width],
    ['clientHeight', height]
  ] as const) {
    Object.defineProperty(el, property, { configurable: true, value });
  }
}

/** A fake user setting source: `composite` is the loaded pillX, `set` a spy. */
function settingsFor(composite?: number): {
  get: jest.Mock;
  set: jest.Mock;
} {
  return {
    get: jest.fn(() => ({ composite })),
    set: jest.fn().mockResolvedValue(undefined)
  };
}

/** A visible status-bar item of the given width, placed before the pill. */
function addItem(width: number): HTMLDivElement {
  const item = document.createElement('div');
  item.className = 'jp-StatusBar-Item';
  setSize(item, width);
  panel.insertBefore(item, pill.node);
  return item;
}

/** An item that renders `flow` px in the statusbar flow and `natural` out of it. */
function addShrinkableItem(natural: number, flow: number): HTMLDivElement {
  const item = document.createElement('div');
  item.className = 'jp-StatusBar-Item';
  Object.defineProperty(item, 'offsetWidth', {
    configurable: true,
    get: () => (item.style.position === 'absolute' ? natural : flow)
  });
  panel.insertBefore(item, pill.node);
  return item;
}

function start(settings?: ISettingRegistry.ISettings): PillDrag {
  drag = new PillDrag(pill);
  drag.start(settings);
  return drag;
}

function grip(): HTMLButtonElement {
  return pill.node.querySelector('.jp-Audio-handle') as HTMLButtonElement;
}

/** Dispatches a pointer event as jsdom allows: a MouseEvent carries the fields read. */
function firePointer(
  type: string,
  target: EventTarget,
  clientX: number
): MouseEvent {
  const event = new MouseEvent(type, {
    bubbles: true,
    cancelable: true,
    button: 0,
    clientX
  });
  target.dispatchEvent(event);
  return event;
}

const settle = (): Promise<void> =>
  new Promise(resolve => setTimeout(resolve, 0));

beforeEach(() => {
  panel = document.createElement('div');
  panel.className = 'jp-StatusBar-Left';
  document.body.appendChild(panel);
  pill = new Widget();
  pill.addClass('jp-Audio-status');
  pill.addClass('jp-Audio-pill');
  panel.appendChild(pill.node);
  setSize(panel, PANEL_WIDTH);
  setSize(pill.node, PILL_WIDTH, 20);
  drag = null;
});

afterEach(() => {
  drag?.dispose();
  drag = null;
  pill.dispose();
  panel.remove();
  jest.useRealTimers();
  jest.restoreAllMocks();
});

describe('layout arithmetic', () => {
  const widths = [60, 80];

  it('packs each side with 4 px gaps', () => {
    expect(leftWidth(widths, 0)).toBe(0);
    expect(leftWidth(widths, 1)).toBe(60);
    expect(leftWidth(widths, 2)).toBe(144);
    expect(rightWidth(widths, 0)).toBe(144);
    expect(rightWidth(widths, 1)).toBe(80);
    expect(rightWidth(widths, 2)).toBe(0);
  });

  it('fits the slot at the 8 px gap', () => {
    expect(slotFit(widths, 67)).toBe(0);
    expect(slotFit(widths, 68)).toBe(1);
    expect(slotFit(widths, 151)).toBe(1);
    expect(slotFit(widths, 152)).toBe(2);
  });

  it('bounds the pill by the items on each side', () => {
    expect(bounds(widths, 1, 800, PILL_WIDTH)).toEqual({ min: 68, max: 565 });
    expect(bounds(widths, 2, 800, PILL_WIDTH)).toEqual({ min: 152, max: 645 });
  });

  it('fits exactly at the packed width plus the 8 px gap', () => {
    // 60 + 4 + 80 packed, the 8 px gap and the 139 px pill need 291 px.
    expect(fits(widths, 291, PILL_WIDTH)).toBe(true);
    expect(fits(widths, 290, PILL_WIDTH)).toBe(false);
  });

  it('clamps, refits the slot and snaps at the two ends', () => {
    expect(place(widths, 72, 800, PILL_WIDTH)).toEqual({ x: 68, slot: 1 });
    expect(place(widths, 76.1, 800, PILL_WIDTH)).toEqual({ x: 76.1, slot: 1 });
    expect(place(widths, -5, 800, PILL_WIDTH).x).toBe(0);
    expect(place(widths, 10000, 800, PILL_WIDTH).x).toBe(645);
    expect(place(widths, 649, 800, PILL_WIDTH).x).toBe(645);
  });

  it('snaps from the given distance to either bound and from 8 px by default', () => {
    expect(place(widths, 168, 800, PILL_WIDTH, 16).x).toBe(152);
    expect(place(widths, 169, 800, PILL_WIDTH, 16).x).toBe(169);
    expect(place(widths, 629, 800, PILL_WIDTH, 16).x).toBe(645);
    expect(place(widths, 628, 800, PILL_WIDTH, 16).x).toBe(628);
    expect(place(widths, 160, 800, PILL_WIDTH).x).toBe(152);
    expect(place(widths, 161, 800, PILL_WIDTH).x).toBe(161);
    expect(place(widths, 152, 323, PILL_WIDTH, 16).x).toBe(152);
    expect(place(widths, 160, 323, PILL_WIDTH, 16).x).toBe(168);
  });
});

describe('held placement', () => {
  const widths = [60, 80];

  it('places a clamped pill on its bound and follows the neighbour width', () => {
    expect(held(widths, 2, 400, 800, PILL_WIDTH, 'min')).toBe(152);
    expect(held([60, 20], 2, 400, 800, PILL_WIDTH, 'min')).toBe(92);
    expect(held(widths, 2, 160, 800, PILL_WIDTH, 'max')).toBe(645);
  });

  it('holds an unclamped x until a bound pushes it and returns after the push', () => {
    expect(held(widths, 2, 300, 800, PILL_WIDTH, null)).toBe(300);
    expect(held([60, 260], 2, 300, 800, PILL_WIDTH, null)).toBe(332);
    expect(held(widths, 2, 300, 800, PILL_WIDTH, null)).toBe(300);
    expect(held(widths, 2, 10000, 800, PILL_WIDTH, null)).toBe(645);
  });
});

describe('over-full fallback', () => {
  it('restores the flow layout and disables the handle and drag when the items do not fit', () => {
    jest.useFakeTimers();
    const first = addItem(100);
    const second = addItem(100);
    // 100 + 4 + 100 packed, the 8 px gap and the 139 px pill need 351 px; 300 cannot hold them.
    setSize(panel, 300);
    // A no-op class removal queues a class mutation in the browser, and the resulting
    // _sync -> _layout -> fallback cycle freezes the tab (ACC-CTRL-128).
    const removeToken = jest.spyOn(DOMTokenList.prototype, 'remove');
    start(settingsFor(210) as unknown as ISettingRegistry.ISettings);
    expect(
      removeToken.mock.calls.some(call => call.indexOf('jp-mod-handle') !== -1)
    ).toBe(false);
    // In the flow the pill is the first flex item, so the bar clips the items to its
    // right rather than the pill past the viewport.
    expect(pill.node.style.getPropertyValue('order')).toBe('-1');

    expect(panel.style.getPropertyValue('flex')).toBe('');
    expect(pill.node.style.getPropertyValue('position')).toBe('');
    expect(pill.node.style.getPropertyValue('left')).toBe('');
    for (const item of [first, second]) {
      expect(item.style.getPropertyValue('position')).toBe('');
      expect(item.style.getPropertyValue('left')).toBe('');
    }

    // The dwell shows no handle, and the handle starts no drag.
    firePointer('pointerenter', pill.node, 0);
    jest.advanceTimersByTime(HOVER_MS);
    expect(pill.node.classList.contains('jp-mod-handle')).toBe(false);
    firePointer('pointerdown', grip(), 200);
    firePointer('pointermove', window, 250);
    expect(pill.node.style.getPropertyValue('z-index')).toBe('');
    expect(pill.node.style.getPropertyValue('left')).toBe('');

    // The flow order goes with the rest of the snapshot on dispose.
    drag?.dispose();
    expect(pill.node.style.getPropertyValue('order')).toBe('');
  });

  it('returns to the absolute layout at the saved x when the items fit again', () => {
    const first = addItem(100);
    const second = addItem(100);
    setSize(panel, 300);
    start(settingsFor(210) as unknown as ISettingRegistry.ISettings);
    expect(pill.node.style.getPropertyValue('position')).toBe('');

    setSize(panel, 800);
    window.dispatchEvent(new Event('resize'));

    expect(panel.style.flex).toBe('1 1 0%');
    for (const item of [first, second]) {
      expect(item.style.position).toBe('absolute');
    }
    // The saved x sits between the packed width of one left item (108) and two (212).
    expect(pill.node.style.left).toBe('210px');
  });

  it('stays in the flow when flex shrink makes the natural widths look small', () => {
    const first = addShrinkableItem(200, 160);
    const second = addShrinkableItem(200, 160);
    // Natural packed 404 plus the gap and pill need 551 px; in flow flex shrink renders
    // the items 160 wide each, which would read as 471 <= 500 and take the layout back.
    setSize(panel, 500);
    start(settingsFor(230) as unknown as ISettingRegistry.ISettings);
    expect(pill.node.style.getPropertyValue('position')).toBe('');
    for (const item of [first, second]) {
      expect(item.style.getPropertyValue('position')).toBe('');
    }

    // A further pass in the restored flow, which renders the narrow widths, still
    // measures the natural widths and stays in the flow.
    window.dispatchEvent(new Event('resize'));
    expect(pill.node.style.getPropertyValue('position')).toBe('');

    // The panel widens past the natural packed width plus the pill: the layout and the
    // saved x return.
    setSize(panel, 600);
    window.dispatchEvent(new Event('resize'));
    for (const item of [first, second]) {
      expect(item.style.position).toBe('absolute');
    }
    expect(pill.node.style.position).toBe('absolute');
    expect(pill.node.style.left).toBe('230px');
  });

  it('stays in the flow when flex shrink makes the pill width look small', () => {
    addItem(100);
    addItem(100);
    // The pill renders 130 px in the flow and 139 px out of it; 345 holds the shrunken
    // 342 px but not the natural 351 px, so the fallback stays.
    Object.defineProperty(pill.node, 'offsetWidth', {
      configurable: true,
      get: () => (pill.node.style.position === 'absolute' ? PILL_WIDTH : 130)
    });
    setSize(panel, 345);
    start(settingsFor(210) as unknown as ISettingRegistry.ISettings);
    expect(pill.node.style.getPropertyValue('position')).toBe('');

    // The panel widens past the natural packed width plus the pill: the layout returns.
    setSize(panel, 360);
    window.dispatchEvent(new Event('resize'));
    expect(pill.node.style.position).toBe('absolute');
    // The pill is clamped to the slot's min bound: the packed left items and the 8 px gap.
    expect(pill.node.style.left).toBe('108px');
  });
});

describe('hover handle', () => {
  it('shows after 600 ms and hides 120 ms after the pointer leaves', () => {
    jest.useFakeTimers();
    start();
    firePointer('pointerenter', pill.node, 0);
    jest.advanceTimersByTime(HOVER_MS - 1);
    expect(pill.node.classList.contains('jp-mod-handle')).toBe(false);
    jest.advanceTimersByTime(1);
    expect(pill.node.classList.contains('jp-mod-handle')).toBe(true);
    firePointer('pointerleave', pill.node, 0);
    jest.advanceTimersByTime(HIDE_MS - 1);
    expect(pill.node.classList.contains('jp-mod-handle')).toBe(true);
    jest.advanceTimersByTime(1);
    expect(pill.node.classList.contains('jp-mod-handle')).toBe(false);
  });
});

describe('drag', () => {
  it('moves the pill 1:1, clamps it in the panel and bounces the crossed item', () => {
    addItem(60);
    const second = addItem(80);
    const settings = settingsFor();
    start(settings as unknown as ISettingRegistry.ISettings);
    expect(pill.node.style.left).toBe('152px');
    const control = document.createElement('button');
    control.className = 'jp-Audio-control';
    control.dataset.vcControl = 'mic';
    pill.node.appendChild(control);

    const handle = grip();
    const down = firePointer('pointerdown', handle, 200);
    expect(down.defaultPrevented).toBe(true);

    firePointer('pointermove', window, 250);
    expect(pill.node.style.left).toBe('202px');

    firePointer('pointermove', window, 2100);
    expect(pill.node.style.left).toBe('645px');

    firePointer('pointermove', window, 148);
    expect(pill.node.style.left).toBe('100px');
    expect(second.style.left).toBe('247px');
    expect(second.style.transition).toBe(BOUNCE);

    firePointer('pointerup', window, 148);
    expect(second.style.transition).toBe('');
    expect(settings.set).toHaveBeenCalledTimes(1);
    expect(settings.set).toHaveBeenCalledWith('pillX', 100);
    expect(handle.classList.contains('jp-Audio-control')).toBe(false);
    expect(handle.dataset.vcControl).toBeUndefined();
    expect(control.className).toBe('jp-Audio-control');
    expect(control.dataset.vcControl).toBe('mic');
  });

  it('snaps to the 8 px gap from 24 px away, keeps it on drop and follows the pointer past it', () => {
    addItem(60);
    addItem(80);
    // A wide right neighbour puts the max bound before the crossing point.
    const right = document.createElement('div');
    setSize(right, 300);
    panel.appendChild(right);
    const settings = settingsFor();
    start(settings as unknown as ISettingRegistry.ISettings);
    expect(pill.node.style.left).toBe('152px');

    // ACC-CTRL-129-MAGNET: 20 px edge to edge from the left neighbour (right edge 144)
    // holds the 8 px gap, 30 px follows the pointer, and a drop at 20 px keeps the gap.
    firePointer('pointerdown', grip(), 200);
    firePointer('pointermove', window, 212);
    expect(pill.node.style.left).toBe('152px');
    firePointer('pointermove', window, 222);
    expect(pill.node.style.left).toBe('174px');
    firePointer('pointermove', window, 212);
    firePointer('pointerup', window, 212);
    expect(pill.node.style.left).toBe('152px');
    expect(settings.set).toHaveBeenLastCalledWith('pillX', 152);

    // The right neighbour 24 px from the panel end snaps to its 8 px gap (max bound 345);
    // 25 px follows the pointer.
    firePointer('pointerdown', grip(), 200);
    firePointer('pointermove', window, 377);
    expect(pill.node.style.left).toBe('345px');
    expect(right.style.left).toBe('492px');
    firePointer('pointermove', window, 376);
    expect(pill.node.style.left).toBe('328px');
    expect(right.style.left).toBe('475px');
  });
});

describe('remembered clamp', () => {
  it('carries a pill dropped on the left bound with the shrinking neighbour', () => {
    addItem(60);
    const second = addItem(80);
    start(settingsFor() as unknown as ISettingRegistry.ISettings);
    expect(pill.node.style.left).toBe('152px');

    // A 4 px drag snaps back to the bound; the drop keeps it.
    firePointer('pointerdown', grip(), 200);
    firePointer('pointermove', window, 204);
    firePointer('pointerup', window, 204);
    expect(pill.node.style.left).toBe('152px');

    // A shrink past the 8 px snap carries the remembered bound with it.
    setSize(second, 20);
    window.dispatchEvent(new Event('resize'));
    expect(pill.node.style.left).toBe('92px');
  });

  it('holds a free drop against a neighbour that comes within the snap distance', () => {
    addItem(60);
    const second = addItem(80);
    start(settingsFor(300) as unknown as ISettingRegistry.ISettings);

    firePointer('pointerdown', grip(), 400);
    firePointer('pointermove', window, 430);
    firePointer('pointerup', window, 430);
    expect(pill.node.style.left).toBe('330px');

    // The grown neighbour's bound lands 4 px below the pill: no push, no move.
    setSize(second, 254);
    window.dispatchEvent(new Event('resize'));
    expect(pill.node.style.left).toBe('330px');
  });

  it('pushes a free pill with a growing neighbour and returns it when it shrinks', () => {
    addItem(60);
    const second = addItem(80);
    start(settingsFor(300) as unknown as ISettingRegistry.ISettings);

    firePointer('pointerdown', grip(), 400);
    firePointer('pointermove', window, 430);
    firePointer('pointerup', window, 430);
    expect(pill.node.style.left).toBe('330px');

    setSize(second, 300);
    window.dispatchEvent(new Event('resize'));
    expect(pill.node.style.left).toBe('372px');

    setSize(second, 80);
    window.dispatchEvent(new Event('resize'));
    expect(pill.node.style.left).toBe('330px');
  });
});

describe('save and restore', () => {
  it('renders a saved x read through the setting', () => {
    start(settingsFor(210) as unknown as ISettingRegistry.ISettings);
    expect(pill.node.style.left).toBe('210px');
  });

  it('saves the rounded rendered x on drop', () => {
    const settings = settingsFor();
    start(settings as unknown as ISettingRegistry.ISettings);
    firePointer('pointerdown', grip(), 200);
    firePointer('pointermove', window, 210);
    firePointer('pointerup', window, 210);
    expect(settings.set).toHaveBeenCalledTimes(1);
    expect(settings.set).toHaveBeenCalledWith('pillX', 18);
  });

  it('clamps on resize without saving and restores the saved x', () => {
    const settings = settingsFor(210);
    start(settings as unknown as ISettingRegistry.ISettings);
    expect(pill.node.style.left).toBe('210px');

    setSize(panel, 300);
    window.dispatchEvent(new Event('resize'));
    expect(pill.node.style.left).toBe('145px');
    expect(settings.set).not.toHaveBeenCalled();

    setSize(panel, PANEL_WIDTH);
    window.dispatchEvent(new Event('resize'));
    expect(pill.node.style.left).toBe('210px');
  });

  it('returns an out-of-bounds saved x when the room grows past it', () => {
    start(settingsFor(700) as unknown as ISettingRegistry.ISettings);
    // 800 px of room cannot hold the saved x: the pill renders at the max bound.
    expect(pill.node.style.left).toBe('645px');

    setSize(panel, 900);
    window.dispatchEvent(new Event('resize'));
    // The room clamp is not a remembered bound, so the pill returns to the saved x.
    expect(pill.node.style.left).toBe('700px');
  });

  it('returns a saved x just past the max bound when the room grows past it', () => {
    start(settingsFor(650) as unknown as ISettingRegistry.ISettings);
    // 650 is 5 px past the max bound: still a room clamp, not a chosen bound.
    expect(pill.node.style.left).toBe('645px');

    setSize(panel, 900);
    window.dispatchEvent(new Event('resize'));
    expect(pill.node.style.left).toBe('650px');
  });
});

describe('observers', () => {
  it('places a child added after start', async () => {
    start();
    const item = document.createElement('div');
    item.className = 'jp-StatusBar-Item';
    setSize(item, 60);
    panel.insertBefore(item, pill.node);
    await settle();
    expect(item.style.position).toBe('absolute');
  });

  it('skips a child that takes no layout space', async () => {
    const hidden = document.createElement('div');
    hidden.className = 'jp-StatusBar-Item lm-mod-hidden';
    setSize(hidden, 0);
    panel.insertBefore(hidden, pill.node);
    start();
    await settle();
    expect(hidden.style.position).toBe('');
    expect(pill.node.style.left).toBe('8px');
  });
});

describe('dispose', () => {
  it('restores every written property and removes the handle', () => {
    const item = addItem(60);
    start(settingsFor() as unknown as ISettingRegistry.ISettings);
    firePointer('pointerdown', grip(), 200);
    firePointer('pointermove', window, 220);
    expect(pill.node.style.zIndex).toBe('1');
    expect(panel.style.flex).toBe('1 1 0%');
    expect(item.style.position).toBe('absolute');

    drag?.dispose();
    expect(panel.style.getPropertyValue('flex')).toBe('');
    expect(panel.style.getPropertyValue('min-width')).toBe('');
    expect(panel.style.getPropertyValue('align-self')).toBe('');
    expect(item.style.getPropertyValue('position')).toBe('');
    expect(item.style.getPropertyValue('left')).toBe('');
    expect(item.style.getPropertyValue('top')).toBe('');
    expect(item.style.getPropertyValue('margin')).toBe('');
    expect(item.style.getPropertyValue('transition')).toBe('');
    expect(pill.node.style.getPropertyValue('position')).toBe('');
    expect(pill.node.style.getPropertyValue('left')).toBe('');
    expect(pill.node.style.getPropertyValue('z-index')).toBe('');
    expect(pill.node.querySelector('.jp-Audio-handle')).toBeNull();
    expect(() => drag?.dispose()).not.toThrow();
  });
});
