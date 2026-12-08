import { expect, galata, test } from '@jupyterlab/galata';
import type { Page } from '@playwright/test';

/**
 * ACC-CTRL-113..129: the free-dragging status-bar pill. A 600 ms hover shows a handle
 * at the pill's left edge; a drag moves the pill along the bar, the items on its right
 * follow it, and a crossed item bounces into the freed space. The drop saves the x as
 * the pillX user setting, and the layout moves no other item and covers none. A drop on
 * a bound remembers that clamp: the pill then follows its neighbour, while an unclamped
 * pill holds its own x until a growing neighbour pushes it and returns when it shrinks.
 *
 * Ids in the test titles are the criteria in docs/acc-crit-audio.md.
 */

const PLUGIN = '@stellarshenson/jupyterlab-audio-extension:plugin';
const PILL = '.jp-Audio-pill';
const HANDLE = `${PILL} .jp-Audio-handle`;
const BAR = '.jp-StatusBar-Widget';

// Galata's settings mock answers the settings requests in the page; these cases start
// from the schema defaults, so pillX is absent on the first load and a fresh save.
test.use({ mockSettings: { ...galata.DEFAULT_SETTINGS } });

interface Box {
  x: number;
  y: number;
  width: number;
  height: number;
}

/**
 * Asserts that the layout controller has taken the pill out of the flow. Galata's app
 * start covers activate, which starts the controller before the lab attaches its shell;
 * the controller's ResizeObserver then lays the pill out in the first rendering update
 * after the attach, and a frame requested inside a frame runs after that update.
 */
async function waitForTakeover(page: Page): Promise<void> {
  const position = await page.evaluate(async selector => {
    await new Promise(resolve =>
      requestAnimationFrame(() => requestAnimationFrame(resolve))
    );
    return getComputedStyle(document.querySelector(selector)!).position;
  }, PILL);
  expect(position).toBe('absolute');
}

/** Resolves after the next rendering update, so a ResizeObserver's layout has run. */
async function nextPaint(page: Page): Promise<void> {
  await page.evaluate(
    () =>
      new Promise(resolve =>
        requestAnimationFrame(() => requestAnimationFrame(resolve))
      )
  );
}

/** Injects a plain status item beside the pill and waits for the controller to place it. */
async function injectItem(
  page: Page,
  id: string,
  where: 'before' | 'after',
  width?: number
): Promise<void> {
  await page.locator(PILL).evaluate(
    (node, args) => {
      const item = document.createElement('div');
      item.className = 'jp-StatusBar-Item';
      item.id = args.id;
      item.textContent = args.id;
      if (args.width !== null) {
        item.style.width = `${args.width}px`;
      }
      if (args.where === 'before') {
        node.before(item);
      } else {
        node.after(item);
      }
    },
    { id, where, width: width ?? null }
  );
  await expect
    .poll(() =>
      page.locator(`#${id}`).evaluate(node => getComputedStyle(node).position)
    )
    .toBe('absolute');
}

/** The pill's left edge in the left panel's coordinates. */
function pillLeft(page: Page): Promise<number> {
  return page.locator(PILL).evaluate(node => {
    const panel = node.parentElement!;
    return (
      node.getBoundingClientRect().left - panel.getBoundingClientRect().left
    );
  });
}

/** The pill's box and every visible status item's box, in viewport coordinates. */
function boxes(page: Page): Promise<{ pill: Box; items: Box[] }> {
  return page.evaluate(() => {
    const pill = document.querySelector('.jp-Audio-pill') as HTMLElement;
    const panel = pill.parentElement!;
    const rect = (el: Element) => {
      const r = el.getBoundingClientRect();
      return { x: r.x, y: r.y, width: r.width, height: r.height };
    };
    const items = Array.from(panel.children)
      .filter(el => el !== pill && (el as HTMLElement).offsetWidth > 0)
      .map(rect);
    return { pill: rect(pill), items };
  });
}

function intersects(a: Box, b: Box): boolean {
  return !(
    a.x + a.width <= b.x + 0.5 ||
    b.x + b.width <= a.x + 0.5 ||
    a.y + a.height <= b.y + 0.5 ||
    b.y + b.height <= a.y + 0.5
  );
}

/** Hovers the pill and waits for the 600 ms dwell to show the handle. */
async function showHandle(page: Page): Promise<{ x: number; y: number }> {
  const pill = page.locator(PILL);
  await pill.hover();
  const handle = page.locator(HANDLE);
  await expect(handle).toBeVisible();
  const box = (await handle.boundingBox())!;
  return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
}

/** Presses the handle at its centre and returns the pointer position. */
async function grab(page: Page): Promise<{ x: number; y: number }> {
  const point = await showHandle(page);
  await page.mouse.move(point.x, point.y);
  await page.mouse.down();
  return point;
}

/** Moves the held pointer in one event, so a snap or a crossing lands in one frame. */
async function moveTo(
  page: Page,
  point: { x: number; y: number },
  dx: number
): Promise<void> {
  await page.mouse.move(point.x + dx, point.y);
}

/** Moves the held pointer in steps, so every intermediate layout runs. */
async function slideTo(
  page: Page,
  point: { x: number; y: number },
  dx: number,
  steps = 8
): Promise<void> {
  for (let i = 1; i <= steps; i++) {
    await page.mouse.move(point.x + (dx * i) / steps, point.y);
  }
}

/** Drags the pill by dx from the handle and drops it. */
async function dragBy(page: Page, dx: number): Promise<void> {
  const point = await grab(page);
  await slideTo(page, point, dx);
  await page.mouse.up();
}

/** The right edge of an injected item in the left panel's coordinates. */
function itemRight(page: Page, id: string): Promise<number> {
  return page.locator(`#${id}`).evaluate(node => {
    const panel = node.parentElement!;
    return (
      node.getBoundingClientRect().right - panel.getBoundingClientRect().left
    );
  });
}

/** Resizes an injected item by delta pixels of rendered width and lets the layout run. */
async function resizeItem(
  page: Page,
  id: string,
  delta: number
): Promise<void> {
  await page.locator(`#${id}`).evaluate((node, d) => {
    const el = node as HTMLElement;
    el.style.width = `${parseFloat(getComputedStyle(el).width) + d}px`;
  }, delta);
  await nextPaint(page);
}

/** The composite value of one plugin setting, as the page's settings API holds it. */
function settingValue(page: Page, name: string): Promise<number | null> {
  return page.evaluate(
    async args => {
      const response = await fetch(`/lab/api/settings/${args[0]}`);
      const body = await response.json();
      return body.settings?.[args[1]] ?? null;
    },
    [PLUGIN, name] as [string, string]
  );
}

test('ACC-CTRL-113-HANDLE: a 600 ms hover shows the drag handle at the pill edge and leaving hides it', async ({
  page
}) => {
  await waitForTakeover(page);
  const pill = page.locator(PILL);
  const handle = page.locator(HANDLE);
  await expect(handle).toBeHidden();

  // Hidden at rest, shown once the pointer rests on the pill past the 600 ms dwell.
  await pill.hover();
  await expect(handle).toBeVisible({ timeout: 2000 });

  // It is drawn at the pill's left edge, outside the outline.
  const handleBox = (await handle.boundingBox())!;
  const pillBox = (await pill.boundingBox())!;
  expect(handleBox.x + handleBox.width).toBeLessThanOrEqual(pillBox.x + 1);
  expect(handleBox.y).toBeGreaterThanOrEqual(pillBox.y - 1);
  expect(handleBox.y + handleBox.height).toBeLessThanOrEqual(
    pillBox.y + pillBox.height + 1
  );

  // Leaving the pill hides it again.
  await page.mouse.move(pillBox.x + pillBox.width / 2, pillBox.y - 40);
  await expect(handle).toBeHidden();
});

test('ACC-CTRL-124-HANDLE-FG: the shown handle paints no background or border and keeps its glyph colour', async ({
  page
}) => {
  await waitForTakeover(page);
  await page.locator(PILL).hover();
  const handle = page.locator(HANDLE);
  await expect(handle).toBeVisible();
  const paint = await handle.evaluate(node => {
    const style = getComputedStyle(node);
    const svg = node.querySelector('svg')!;
    return {
      background: style.backgroundColor,
      border: style.borderStyle,
      glyph: getComputedStyle(svg).color
    };
  });
  expect(paint.background).toBe('rgba(0, 0, 0, 0)');
  expect(paint.border).toBe('none');
  expect(paint.glyph).not.toBe('rgba(0, 0, 0, 0)');
});

test('ACC-CTRL-114-NO-SHIFT: the handle takes no layout space and moves neither the pill nor a neighbour', async ({
  page
}) => {
  await waitForTakeover(page);
  await injectItem(page, 'vc-next', 'after');
  const before = await boxes(page);

  await page.locator(PILL).hover();
  await expect(page.locator(HANDLE)).toBeVisible();
  const during = await boxes(page);

  await page.mouse.move(0, 0);
  await expect(page.locator(HANDLE)).toBeHidden();
  const after = await boxes(page);

  for (const snapshot of [during, after]) {
    expect(snapshot.items.length).toBe(before.items.length);
    expect(snapshot.pill.x).toBeCloseTo(before.pill.x, 0);
    expect(snapshot.pill.y).toBeCloseTo(before.pill.y, 0);
    expect(snapshot.pill.width).toBeCloseTo(before.pill.width, 0);
    expect(snapshot.pill.height).toBeCloseTo(before.pill.height, 0);
    for (let i = 0; i < before.items.length; i++) {
      expect(snapshot.items[i].x).toBeCloseTo(before.items[i].x, 0);
      expect(snapshot.items[i].y).toBeCloseTo(before.items[i].y, 0);
      expect(snapshot.items[i].width).toBeCloseTo(before.items[i].width, 0);
      expect(snapshot.items[i].height).toBeCloseTo(before.items[i].height, 0);
    }
  }
});

test('ACC-CTRL-115-DRAG-MOVE: dragging the handle 100 px each way moves the pill and keeps it in the bar', async ({
  page
}) => {
  await waitForTakeover(page);
  const pill = page.locator(PILL);
  const start = (await pill.boundingBox())!;

  await dragBy(page, 100);
  const right = (await pill.boundingBox())!;
  expect(right.x - start.x).toBeCloseTo(100, 0);

  await dragBy(page, -100);
  const back = (await pill.boundingBox())!;
  expect(back.x - right.x).toBeCloseTo(-100, 0);

  const bar = (await page.locator(BAR).boundingBox())!;
  for (const box of [right, back]) {
    expect(box.x).toBeGreaterThanOrEqual(bar.x - 0.5);
    expect(box.x + box.width).toBeLessThanOrEqual(bar.x + bar.width + 0.5);
  }
});

test('ACC-CTRL-116-NO-ACTION: a drag from the handle runs no pill control', async ({
  page
}) => {
  await waitForTakeover(page);
  const pill = page.locator(PILL);
  const state = () =>
    pill.evaluate(node => ({
      state: (node as HTMLElement).dataset.vcState,
      player: (node as HTMLElement).dataset.vcPlayer,
      face: (node.querySelector('[data-vc-control="play"]') as HTMLElement)
        .dataset.vcFace,
      disabled: Array.from(node.querySelectorAll('[data-vc-control]')).map(
        el => [
          (el as HTMLElement).dataset.vcControl,
          (el as HTMLButtonElement).disabled
        ]
      )
    }));
  const tabs = page
    .getByRole('main')
    .getByRole('tab', { name: 'Audio Settings' });

  const before = await state();
  await expect(tabs).toHaveCount(0);

  const players: string[] = [];
  page.on('request', request => {
    if (
      request.method() === 'POST' &&
      request.url().includes('/jupyterlab-audio-extension/player')
    ) {
      players.push(request.postDataJSON()?.action ?? '');
    }
  });
  // Runs after the handle's own pointerdown handler, which prevents the browser default.
  await page.evaluate(() => {
    (window as any).__vcDownPrevented = null;
    document
      .querySelector('.jp-Audio-handle')!
      .addEventListener('pointerdown', ev => {
        (window as any).__vcDownPrevented = ev.defaultPrevented;
      });
  });

  await dragBy(page, 120);
  await dragBy(page, -60);

  expect(await state()).toEqual(before);
  await expect(tabs).toHaveCount(0);
  // Only the periodic status poll may reach the player route.
  expect(players.filter(action => action !== 'status')).toEqual([]);
  expect(await page.evaluate(() => (window as any).__vcDownPrevented)).toBe(
    true
  );
  // The handle is a drag affordance, never a pill control.
  await expect(page.locator(HANDLE)).not.toHaveClass(/jp-Audio-control/);
});

test('ACC-CTRL-117/122-SNAP-SWAP: the pill snaps to the 8 px gap and the crossed item bounces into the freed space', async ({
  page
}) => {
  await waitForTakeover(page);
  await injectItem(page, 'vc-right-neighbour', 'after', 80);

  const geom = await page.evaluate(() => {
    const pill = document.querySelector('.jp-Audio-pill') as HTMLElement;
    const panel = pill.parentElement!;
    const panelLeft = panel.getBoundingClientRect().left;
    const rect = (el: Element) => {
      const r = el.getBoundingClientRect();
      return { left: r.left - panelLeft, right: r.right - panelLeft };
    };
    const pillBox = rect(pill);
    const neighbours = Array.from(panel.children).filter(
      el => el !== pill && (el as HTMLElement).offsetWidth > 0
    );
    const lastLeft = Math.max(
      0,
      ...neighbours
        .filter(el => rect(el).right <= pillBox.left + 0.5)
        .map(el => rect(el).right)
    );
    const neighbour = document.getElementById(
      'vc-right-neighbour'
    ) as HTMLElement;
    return { R: lastLeft, w: neighbour.offsetWidth, pillX: pillBox.left };
  });
  // The default x is the flow position: the last left item, an 8 px gap, the pill.
  expect(geom.pillX).toBeCloseTo(geom.R + 8, 0);

  // Within 8 px beyond the gap, the pill snaps to exactly the 8 px gap.
  await dragBy(page, geom.R + 12 - geom.pillX);
  expect(await pillLeft(page)).toBeCloseTo(geom.R + 8, 0);

  // Further, the neighbour's width is freed and it becomes a left item, packed 4 px
  // after the last one; the pill lands 8 px right of it. Stop 1 px short, then cross in
  // one move, so the bounce is set on that move and read before any later layout.
  const beforeCross = await pillLeft(page);
  const point = await grab(page);
  await page.evaluate(() => {
    (window as any).__vcTransition = null;
    window.addEventListener('pointermove', () => {
      const neighbour = document.getElementById('vc-right-neighbour');
      if (!neighbour) {
        return;
      }
      const style = getComputedStyle(neighbour);
      if (style.transitionProperty === 'left') {
        (window as any).__vcTransition = [
          style.transitionProperty,
          style.transitionDuration,
          style.transitionTimingFunction
        ];
      }
    });
    // Armed before the crossing move: the bounce's own end event, not a timeout.
    (window as any).__vcBounce = new Promise(resolve => {
      const neighbour = document.getElementById('vc-right-neighbour')!;
      const done = (ev: TransitionEvent): void => {
        if (ev.propertyName === 'left') {
          neighbour.removeEventListener('transitionend', done);
          resolve(null);
        }
      };
      neighbour.addEventListener('transitionend', done);
    });
  });
  await moveTo(page, point, geom.R + geom.w + 11 - beforeCross);
  expect(await pillLeft(page)).toBeCloseTo(geom.R + geom.w + 11, 0);
  await moveTo(page, point, geom.R + geom.w + 16 - beforeCross);
  const transition = await page.evaluate(() => (window as any).__vcTransition);
  expect(transition).toEqual([
    'left',
    '0.22s',
    'cubic-bezier(0.34, 1.56, 0.64, 1)'
  ]);
  await page.mouse.up();
  await page.evaluate(() => (window as any).__vcBounce); // the 220 ms bounce ends

  // The neighbour is packed left of the pill at the 4 px item gap, the pill 8 px after
  // it, and no item overlaps the pill at rest.
  const settled = await page.evaluate(() => {
    const pill = document.querySelector('.jp-Audio-pill') as HTMLElement;
    const panel = pill.parentElement!;
    const panelLeft = panel.getBoundingClientRect().left;
    const neighbour = document.getElementById(
      'vc-right-neighbour'
    ) as HTMLElement;
    const n = neighbour.getBoundingClientRect();
    const p = pill.getBoundingClientRect();
    const items = Array.from(panel.children)
      .filter(el => el !== pill && (el as HTMLElement).offsetWidth > 0)
      .map(el => {
        const r = el.getBoundingClientRect();
        return { x: r.x - panelLeft, right: r.right - panelLeft };
      });
    return {
      neighbourLeft: n.left - panelLeft,
      pillLeft: p.left - panelLeft,
      pillRight: p.right - panelLeft,
      gap: p.left - n.right,
      items
    };
  });
  expect(settled.neighbourLeft).toBeCloseTo(geom.R + 4, 0);
  expect(settled.pillLeft).toBeCloseTo(geom.R + geom.w + 12, 0);
  expect(settled.gap).toBeCloseTo(8, 0);
  for (const item of settled.items) {
    expect(
      item.right <= settled.pillLeft + 0.5 || item.x >= settled.pillRight - 0.5
    ).toBe(true);
  }
});

test('ACC-CTRL-129-MAGNET: a dragged pill snaps to the 8 px gap from 24 px away and follows the pointer past it', async ({
  page
}) => {
  await waitForTakeover(page);
  await injectItem(page, 'vc-left-129', 'before', 120);
  const edge = await itemRight(page, 'vc-left-129');
  const start = await pillLeft(page);
  expect(start - edge).toBeCloseTo(8, 0);

  // Held 20 px edge to edge from the neighbour, the pill sits at the 8 px gap.
  const point = await grab(page);
  await slideTo(page, point, edge + 20 - start);
  expect((await pillLeft(page)) - edge).toBeCloseTo(8, 0);

  // The drop keeps the snap.
  await page.mouse.up();
  expect((await pillLeft(page)) - edge).toBeCloseTo(8, 0);

  // Held 30 px edge to edge, the pill follows the pointer.
  const again = await grab(page);
  await slideTo(page, again, edge + 30 - start);
  expect((await pillLeft(page)) - edge).toBeCloseTo(30, 0);
});

test('ACC-CTRL-118-REMEMBER: the dropped x is a user setting and reloads restore it', async ({
  page
}) => {
  await waitForTakeover(page);
  const start = await pillLeft(page);
  await dragBy(page, 120);
  const saved = await pillLeft(page);
  expect(saved - start).toBeCloseTo(120, 0);
  await expect.poll(() => settingValue(page, 'pillX')).toBe(Math.round(saved));

  for (let i = 0; i < 2; i++) {
    await page.reload();
    await waitForTakeover(page);
    expect(Math.abs((await pillLeft(page)) - saved)).toBeLessThanOrEqual(1);
  }
});

test.describe('a new browser tab', () => {
  // The drop writes through to the test server's scratch user settings folder.
  test.use({ mockSettings: false });

  test('ACC-CTRL-118-REMEMBER: a new browser tab restores the dropped x', async ({
    page,
    baseURL,
    waitForApplication
  }) => {
    await waitForTakeover(page);
    await dragBy(page, 120);
    const saved = await pillLeft(page);
    await expect
      .poll(() => settingValue(page, 'pillX'))
      .toBe(Math.round(saved));

    // Galata's goto waits for the app start. A workspace of its own: the first tab holds
    // the default one, and the lab would redirect a second tab away from it.
    const tab = galata.addHelpersToPage(
      await page.context().newPage(),
      baseURL!,
      waitForApplication
    );
    await tab.goto('workspaces/acc-ctrl-118-tab?reset');
    await waitForTakeover(tab);
    expect(Math.abs((await pillLeft(tab)) - saved)).toBeLessThanOrEqual(1);
    await tab.close();
  });
});

test('ACC-CTRL-119-STAY: the pill stays at its saved x without a drag', async ({
  page
}) => {
  await waitForTakeover(page);
  await dragBy(page, 90);
  const saved = await pillLeft(page);
  await expect.poll(() => settingValue(page, 'pillX')).toBe(Math.round(saved));

  // Past the pill's 2 s status poll: the poll repaints the pill and moves nothing.
  await page.waitForResponse(response =>
    response.url().includes('no_track_activity=1')
  );
  await page.evaluate(
    () => new Promise(resolve => requestAnimationFrame(resolve))
  );
  expect(Math.abs((await pillLeft(page)) - saved)).toBeLessThanOrEqual(0.5);

  for (let i = 0; i < 2; i++) {
    await page.reload();
    await waitForTakeover(page);
    expect(Math.abs((await pillLeft(page)) - saved)).toBeLessThanOrEqual(1);
  }
});

test('ACC-CTRL-120-RESIZE: a resize clamps the pill without overwriting the saved x', async ({
  page
}) => {
  await page.setViewportSize({ width: 1400, height: 900 });
  await waitForTakeover(page);
  // The CI status bar has few right-side items, so the old 160 px saved left stayed inside the 700 px bound.
  await dragBy(page, 1000);
  const saved = await pillLeft(page);
  await expect.poll(() => settingValue(page, 'pillX')).toBe(Math.round(saved));

  const pillWidth = await page
    .locator(PILL)
    .evaluate(node => (node as HTMLElement).offsetWidth);

  // Narrow: the pill clamps into the panel, keeping the saved x in the setting.
  await page.setViewportSize({ width: 700, height: 900 });
  await nextPaint(page);
  const room = await page
    .locator(PILL)
    .evaluate(node => node.parentElement!.clientWidth);
  const clamped = await pillLeft(page);
  expect(clamped).toBeLessThan(saved);
  expect(clamped).toBeGreaterThanOrEqual(0);
  expect(clamped).toBeCloseTo(room - 16 - pillWidth, 0);
  expect(clamped + pillWidth).toBeLessThanOrEqual(room + 0.5);
  expect(await settingValue(page, 'pillX')).toBe(Math.round(saved));

  const bar = (await page.locator(BAR).boundingBox())!;
  const box = (await page.locator(PILL).boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(bar.x - 0.5);
  expect(box.x + box.width).toBeLessThanOrEqual(bar.x + bar.width + 0.5);

  // Wide again: the saved x returns.
  await page.setViewportSize({ width: 1400, height: 900 });
  await expect.poll(() => pillLeft(page)).toBeCloseTo(saved, 0);
  expect(await settingValue(page, 'pillX')).toBe(Math.round(saved));
});

test('the pill hides below 630 px and a window resize shows it again', async ({
  page
}) => {
  await page.setViewportSize({ width: 1400, height: 900 });
  await waitForTakeover(page);
  const pill = page.locator(PILL);
  await expect(pill).toBeVisible();

  // Narrowing past 630 px hides the pill through the platform's priority rule.
  await page.setViewportSize({ width: 600, height: 900 });
  await expect(pill).toBeHidden();
  // While the pill is hidden, no panel child keeps the layout's absolute position.
  await expect
    .poll(() =>
      pill.evaluate(node =>
        Array.from(node.parentElement!.children).some(
          el => (el as HTMLElement).style.position === 'absolute'
        )
      )
    )
    .toBe(false);

  // Widening shows it again and the controller lays it out in the bar.
  await page.setViewportSize({ width: 1400, height: 900 });
  await expect(pill).toBeVisible();
  await waitForTakeover(page);

  // A fresh load at 600 px starts hidden; widening shows and places the pill.
  await page.setViewportSize({ width: 600, height: 900 });
  // App start only: galata's Launcher wait timed out once in the full suite. The status
  // bar registers and hides the pill inside activate, which the app start covers.
  await page.reload({ waitForIsReady: false });
  expect(await page.locator(PILL).count()).toBe(1);
  expect(await page.locator(PILL).isHidden()).toBe(true);
  await page.setViewportSize({ width: 1400, height: 900 });
  await expect(page.locator(PILL)).toBeVisible();
  await waitForTakeover(page);
});

test('ACC-CTRL-121-SHARED: items on both sides stay uncovered and clickable at rest and after a drop', async ({
  page
}) => {
  await waitForTakeover(page);
  await page.locator(PILL).evaluate(node => {
    const make = (id: string) => {
      const item = document.createElement('div');
      item.className = 'jp-StatusBar-Item';
      item.id = id;
      item.textContent = id;
      item.dataset.clicks = '0';
      item.addEventListener('click', () => {
        item.dataset.clicks = String(Number(item.dataset.clicks) + 1);
      });
      return item;
    };
    node.before(make('vc-left-neighbour'));
    node.after(make('vc-right-neighbour'));
  });
  for (const id of ['vc-left-neighbour', 'vc-right-neighbour']) {
    await expect
      .poll(() =>
        page.locator(`#${id}`).evaluate(node => getComputedStyle(node).position)
      )
      .toBe('absolute');
  }

  const expectClear = async (): Promise<void> => {
    const { pill, items } = await boxes(page);
    expect(items.length).toBeGreaterThan(1);
    for (const item of items) {
      expect(intersects(pill, item)).toBe(false);
    }
  };
  const click = async (id: string): Promise<void> => {
    const item = page.locator(`#${id}`);
    const before = Number(await item.getAttribute('data-clicks'));
    await item.click();
    await expect(item).toHaveAttribute('data-clicks', String(before + 1));
  };

  await expectClear();
  await click('vc-left-neighbour');
  await click('vc-right-neighbour');

  // A drop re-packs the bar; neither neighbour is covered or made unclickable.
  await dragBy(page, 120);
  await expectClear();
  await click('vc-left-neighbour');
  await click('vc-right-neighbour');
});

test('ACC-CTRL-125-SNAP-FOLLOW: a pill clamped to a neighbour follows its grow and shrink', async ({
  page
}) => {
  await waitForTakeover(page);
  await injectItem(page, 'vc-left-125', 'before', 120);

  // A drop 4 px past the 8 px gap snaps onto it and keeps the left bound.
  await dragBy(page, 4);
  const snapped = await pillLeft(page);
  expect(
    Math.abs(snapped - (await itemRight(page, 'vc-left-125')) - 8)
  ).toBeLessThanOrEqual(0.5);

  // The neighbour grows: the remembered bound carries the pill right with it.
  await resizeItem(page, 'vc-left-125', 60);
  const grown = await itemRight(page, 'vc-left-125');
  expect(await pillLeft(page)).toBeCloseTo(grown + 8, 0);
  expect((await pillLeft(page)) - snapped).toBeGreaterThan(50);

  // It shrinks back past the snap distance: the pill returns to the gap.
  await resizeItem(page, 'vc-left-125', -60);
  const shrunk = await itemRight(page, 'vc-left-125');
  expect(await pillLeft(page)).toBeCloseTo(shrunk + 8, 0);
  expect(await pillLeft(page)).toBeCloseTo(snapped, 0);
});

test('ACC-CTRL-126-FREE-MOVE: an unclamped pill holds its x while a neighbour resizes', async ({
  page
}) => {
  await waitForTakeover(page);
  await injectItem(page, 'vc-left-126', 'before', 120);

  // A drop in free space, 48 px clear of the 8 px gap, is not clamped.
  await dragBy(page, 40);
  const own = await pillLeft(page);
  expect(own - (await itemRight(page, 'vc-left-126'))).toBeGreaterThan(40);

  // The neighbour grows so its bound lands 4 px short of the pill: not a push, no move.
  await resizeItem(page, 'vc-left-126', 36);
  expect(await pillLeft(page)).toBeCloseTo(own, 0);

  // The neighbour shrinks away again: the pill's own x is untouched.
  await resizeItem(page, 'vc-left-126', -36);
  expect(await pillLeft(page)).toBeCloseTo(own, 0);
});

test('ACC-CTRL-127-PUSH-BACK: a growing neighbour pushes the pill and the shrink returns it', async ({
  page
}) => {
  await waitForTakeover(page);
  await injectItem(page, 'vc-left-127', 'before', 120);

  await dragBy(page, 40);
  const own = await pillLeft(page);

  // 80 px of growth carries the left bound 40 px past the pill's own x.
  await resizeItem(page, 'vc-left-127', 80);
  const grown = await itemRight(page, 'vc-left-127');
  expect(await pillLeft(page)).toBeCloseTo(grown + 8, 0);
  expect((await pillLeft(page)) - own).toBeGreaterThan(35);

  // The neighbour shrinks back: the push is transient and the pill returns to its x.
  await resizeItem(page, 'vc-left-127', -80);
  expect(await pillLeft(page)).toBeCloseTo(own, 0);
});

test('ACC-CTRL-128-FALLBACK: an over-full bar returns to the flow and the saved layout comes back', async ({
  page
}) => {
  await page.setViewportSize({ width: 700, height: 900 });
  await waitForTakeover(page);
  // Save an x first, so the return can be compared with the user's chosen position.
  await dragBy(page, 20);
  const saved = await pillLeft(page);
  await expect.poll(() => settingValue(page, 'pillX')).toBe(Math.round(saved));

  // Inject plain items until the packed items and the pill exceed the left panel.
  const ids = await page.evaluate(() => {
    const pill = document.querySelector('.jp-Audio-pill') as HTMLElement;
    const panel = pill.parentElement!;
    const shown = () =>
      Array.from(panel.children).filter(
        el => el !== pill && (el as HTMLElement).offsetWidth > 0
      ) as HTMLElement[];
    const required = () =>
      shown().reduce(
        (sum, el, i) => sum + el.offsetWidth + (i > 0 ? 4 : 0),
        0
      ) +
      8 +
      pill.offsetWidth;
    // One item just past the room: enough to overflow without pushing the pill off the bar.
    const width = Math.max(24, panel.clientWidth - required() + 24);
    const ids: string[] = [];
    while (required() <= panel.clientWidth) {
      const item = document.createElement('div');
      item.className = 'jp-StatusBar-Item';
      item.id = `vc-fallback-${ids.length}`;
      item.textContent = 'injected';
      item.style.width = `${width}px`;
      pill.before(item);
      ids.push(item.id);
    }
    return ids;
  });
  expect(ids.length).toBeGreaterThan(0);

  // The bar is back in its own flow: nothing is absolutely positioned any more.
  for (const id of ids) {
    await expect
      .poll(() =>
        page.locator(`#${id}`).evaluate(node => getComputedStyle(node).position)
      )
      .not.toBe('absolute');
  }
  await expect
    .poll(() =>
      page.locator(PILL).evaluate(node => getComputedStyle(node).position)
    )
    .not.toBe('absolute');

  // The pill stays visible and its gear opens the Audio Settings tab.
  const gear = page.locator(`${PILL} [data-vc-control="gear"]`);
  await expect(gear).toBeVisible();
  await gear.click();
  await expect(
    page.getByRole('main').getByRole('tab', { name: 'Audio Settings' })
  ).toBeVisible();

  // Remove the injected items: the absolute layout and the saved x return.
  await page.evaluate(ids => {
    for (const id of ids) {
      document.getElementById(id)?.remove();
    }
  }, ids);
  await expect
    .poll(() =>
      page.locator(PILL).evaluate(node => getComputedStyle(node).position)
    )
    .toBe('absolute');
  await expect.poll(() => pillLeft(page)).toBeCloseTo(saved, 0);
  expect(await settingValue(page, 'pillX')).toBe(Math.round(saved));
});

test('ACC-CTRL-128-FALLBACK: long unshrinkable items keep the pill and its gear on screen', async ({
  page
}) => {
  await page.setViewportSize({ width: 700, height: 900 });
  await waitForTakeover(page);

  // Three long, unshrinkable items overflow the left panel above 630 px.
  const ids = await page.evaluate(() => {
    const pill = document.querySelector('.jp-Audio-pill') as HTMLElement;
    const ids: string[] = [];
    for (let i = 0; i < 3; i++) {
      const item = document.createElement('div');
      item.className = 'jp-StatusBar-Item';
      item.id = `vc-long-${i}`;
      item.textContent = 'a long status item that cannot shrink';
      item.style.width = '300px';
      item.style.flexShrink = '0';
      pill.before(item);
      ids.push(item.id);
    }
    return ids;
  });
  expect(ids.length).toBe(3);

  // The bar returns to the flow with the pill as its first item.
  await expect
    .poll(() =>
      page.locator(PILL).evaluate(node => getComputedStyle(node).position)
    )
    .not.toBe('absolute');
  await expect
    .poll(() => page.locator(PILL).evaluate(node => node.style.order))
    .toBe('-1');

  // The pill and its gear stay inside the viewport, and the gear still opens
  // Audio Settings.
  const inset = await page.evaluate(() => {
    const pill = document.querySelector('.jp-Audio-pill') as HTMLElement;
    const gear = pill.querySelector('[data-vc-control="gear"]') as HTMLElement;
    const box = (el: Element) => {
      const r = el.getBoundingClientRect();
      return { left: r.left, right: r.right };
    };
    return { width: window.innerWidth, pill: box(pill), gear: box(gear) };
  });
  for (const part of [inset.pill, inset.gear]) {
    expect(part.left).toBeGreaterThanOrEqual(0);
    expect(part.right).toBeLessThanOrEqual(inset.width + 0.5);
  }
  await page.locator(`${PILL} [data-vc-control="gear"]`).click();
  await expect(
    page.getByRole('main').getByRole('tab', { name: 'Audio Settings' })
  ).toBeVisible();

  // Removing the items brings back the absolute layout.
  await page.evaluate(ids => {
    for (const id of ids) {
      document.getElementById(id)?.remove();
    }
  }, ids);
  await expect
    .poll(() =>
      page.locator(PILL).evaluate(node => getComputedStyle(node).position)
    )
    .toBe('absolute');
});
