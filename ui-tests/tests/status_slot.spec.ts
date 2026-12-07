import { expect, galata, test } from '@jupyterlab/galata';
import { spawnSync } from 'child_process';
import * as fs from 'fs';
import * as path from 'path';

/**
 * ACC-CTRL-96: the AudioStatus toolbar slot in the status pill. A user "toolbar" setting puts
 * two items in it: one on this extension's audio:toggle command, and one on a command no
 * extension registers, as when the extension that contributes it is disabled.
 *
 * ACC-CTRL-99 to 101: the gear that ends the pill and the Audio Settings tab it opens. A user
 * "toolbar" setting of the card list names one card no extension makes.
 *
 * ACC-STATUS-37 (jupyterlab_dictation_extension): the pill without these user settings, in a
 * lab where no extension fills the slot.
 */

const PLUGIN = '@stellarshenson/jupyterlab-audio-extension:plugin';
const CARDS = '@stellarshenson/jupyterlab-audio-extension:cards';
const PILL = '.jp-Audio-pill';
const GEAR = `${PILL} [data-vc-control="gear"]`;
const SETTINGS_TAB = '.jp-AudioSettings';
const BOARD = `${SETTINGS_TAB} .jp-AudioSettings-board`;
const EMPTY_CARD = `${SETTINGS_TAB} .jp-AudioSettings-emptyCard`;

test.use({
  mockSettings: {
    ...galata.DEFAULT_SETTINGS,
    [PLUGIN]: {
      toolbar: [
        { name: 'slot-item', command: 'audio:toggle', icon: 'audio:mic' },
        {
          name: 'slot-missing',
          command: 'test:not-registered',
          icon: 'audio:mic'
        }
      ]
    },
    [CARDS]: {
      toolbar: [{ name: 'card-missing' }]
    }
  }
});

test('ACC-CTRL-96: an AudioStatus item renders in the pill right of the microphone at its size', async ({
  page
}) => {
  const pill = page.locator(PILL);
  const mic = pill.locator('[data-vc-control="mic"]');
  const play = pill.locator('[data-vc-control="play"]');
  const item = pill.locator(
    '.jp-Audio-slot [data-jp-item-name="slot-item"] .jp-ToolbarButtonComponent'
  );
  await expect(item).toBeVisible();
  await expect(
    pill.locator('.jp-Audio-slot [data-jp-item-name="slot-missing"]')
  ).toBeHidden();

  // One more divider than the bare pill's three: the slot's own, left of the item.
  await expect(pill.locator('.jp-Audio-divider')).toHaveCount(4);

  const micBox = (await mic.boundingBox())!;
  const itemBox = (await item.boundingBox())!;
  const playBox = (await play.boundingBox())!;
  expect(itemBox.x).toBeGreaterThan(micBox.x + micBox.width);
  expect(itemBox.x + itemBox.width).toBeLessThan(playBox.x);
  expect(itemBox.width).toBeCloseTo(micBox.width, 0);
  expect(itemBox.height).toBeCloseTo(micBox.height, 0);
  expect(itemBox.y).toBeCloseTo(micBox.y, 0);
});

test('ACC-CTRL-97-SLOTFLAT: a slot item hovered, pressed or toggled keeps a transparent background', async ({
  page
}) => {
  const item = page.locator(
    `${PILL} .jp-Audio-slot [data-jp-item-name="slot-item"] .jp-ToolbarButtonComponent`
  );
  await expect(item).toBeVisible();
  const paint = () =>
    item.evaluate(node => {
      const style = getComputedStyle(node);
      return [style.backgroundColor, style.boxShadow];
    });
  const flat = ['rgba(0, 0, 0, 0)', 'none'];
  expect(await paint()).toEqual(flat);

  await item.hover();
  expect(await paint()).toEqual(flat);
  await page.mouse.down();
  expect(await paint()).toEqual(flat);
  // Released away from the item: no click, so capture stays off.
  await page.mouse.move(0, 0);
  await page.mouse.up();

  // A toggled command marks its button aria-pressed, which the button paints as an inset shadow.
  await item.evaluate(node => node.setAttribute('aria-pressed', 'true'));
  expect(await paint()).toEqual(flat);
});

test('ACC-CTRL-98-SPACING: 8 px or more of space between the pill and the status bar items on each side', async ({
  page
}) => {
  const pill = page.locator(PILL);
  await expect(pill).toBeVisible();
  // The pill is the last left item by default; a plain status bar item stands in for one of
  // higher rank from another extension.
  await pill.evaluate(node => {
    const right = document.createElement('div');
    right.className = 'jp-StatusBar-Item';
    right.id = 'acc-ctrl-98-right';
    right.textContent = 'right';
    node.after(right);
  });
  // The layout controller places every visible item absolutely; measure once it has placed
  // the stand-in, not in the same block that injects it.
  await expect
    .poll(() =>
      page
        .locator('#acc-ctrl-98-right')
        .evaluate(node => getComputedStyle(node).position)
    )
    .toBe('absolute');
  const gaps = await pill.evaluate(node => {
    const shown = Array.from(node.parentElement!.children).filter(
      item => item.getBoundingClientRect().width > 0
    );
    const at = shown.indexOf(node);
    const box = node.getBoundingClientRect();
    return [
      box.left - shown[at - 1].getBoundingClientRect().right,
      shown[at + 1].getBoundingClientRect().left - box.right
    ];
  });
  expect(gaps[0]).toBeGreaterThanOrEqual(8);
  expect(gaps[1]).toBeGreaterThanOrEqual(8);
});

test('ACC-CTRL-99-GEAR: the gear opens one Audio Settings tab in the main area and a second click focuses it', async ({
  page
}) => {
  const pill = page.locator(PILL);
  const gear = page.locator(GEAR);
  const tab = page
    .getByRole('main')
    .getByRole('tab', { name: 'Audio Settings' });
  const content = page.locator(SETTINGS_TAB);
  await expect(gear).toBeVisible();
  await expect(
    pill.locator('.jp-Audio-slot [data-jp-item-name="slot-item"]')
  ).toBeVisible();

  // Rightmost: right of the pause control and of the slot item, at the pill's right edge.
  const gearBox = (await gear.boundingBox())!;
  const pillBox = (await pill.boundingBox())!;
  for (const other of [
    '[data-vc-control="mic"]',
    '[data-vc-control="play"]',
    '[data-vc-control="pause"]',
    '.jp-Audio-slot [data-jp-item-name="slot-item"]'
  ]) {
    const box = (await pill.locator(other).boundingBox())!;
    expect(box.x + box.width).toBeLessThanOrEqual(gearBox.x);
  }
  expect(gearBox.x + gearBox.width).toBeGreaterThan(
    pillBox.x + pillBox.width - 2
  );
  // No audio control: a broken audio system marks the microphone, not the gear. One
  // evaluate, because the next status poll repaints the root attribute.
  const marks = await pill.evaluate(node => {
    node.dataset.vcSystem = 'off';
    return ['mic', 'gear'].map(
      name =>
        getComputedStyle(
          node.querySelector(`[data-vc-control="${name}"]`)!,
          '::after'
        ).content
    );
  });
  expect(marks[0]).not.toBe('none');
  expect(marks[1]).toBe('none');

  // Nothing is open before the click, and the gear keeps no expanded state.
  await expect(tab).toHaveCount(0);
  await expect(content).toHaveCount(0);
  expect(await gear.getAttribute('aria-haspopup')).toBeNull();
  expect(await gear.getAttribute('aria-expanded')).toBeNull();

  await gear.click();
  await expect(tab).toHaveCount(1);
  await expect(tab).toHaveAttribute('aria-selected', 'true');
  await expect(content).toBeVisible();

  // ACC-CTRL-110-PAGE-CHROME: the head starts at the tab's top edge and the body scrolls
  // under it, holding the board.
  const head = page.locator(`${SETTINGS_TAB} .jp-AudioSettings-pageHead`);
  const body = page.locator(`${SETTINGS_TAB} .jp-AudioSettings-body`);
  await expect(head).toBeVisible();
  const headBox = (await head.boundingBox())!;
  const contentBox = (await content.boundingBox())!;
  expect(Math.abs(headBox.y - contentBox.y)).toBeLessThanOrEqual(1);
  await expect(body.locator('.jp-AudioSettings-board')).toBeVisible();
  expect(await body.evaluate(node => getComputedStyle(node).overflowY)).toBe(
    'auto'
  );

  // The Capture card holds the standard jp-switch: a click saves, a second click restores.
  const autoConnect = page.locator(`${SETTINGS_TAB} .jp-switch`);
  await expect(autoConnect).toBeVisible();
  await expect(autoConnect).toHaveAttribute('role', 'switch');
  const initial = await autoConnect.getAttribute('aria-checked');
  await autoConnect.click();
  await expect(autoConnect).toHaveAttribute(
    'aria-checked',
    initial === 'true' ? 'false' : 'true'
  );
  await autoConnect.click();
  await expect(autoConnect).toHaveAttribute('aria-checked', initial!);
  // The switch paints no rectangle on hover: the track alone shows the control.
  await autoConnect.hover();
  const hoverBackground = await autoConnect.evaluate(
    node => getComputedStyle(node).backgroundColor
  );
  expect(hoverBackground).toBe('rgba(0, 0, 0, 0)');

  // A second click focuses the same tab: switch away, then click the gear again.
  await page.evaluate(async () => {
    await (window as any).jupyterapp.commands.execute('launcher:create');
  });
  await expect(tab).toHaveAttribute('aria-selected', 'false');
  await gear.click();
  await expect(tab).toHaveCount(1);
  await expect(tab).toHaveAttribute('aria-selected', 'true');
  await expect(content).toBeVisible();

  // Closing the tab ends it.
  await tab.locator('.lm-TabBar-tabCloseIcon').click();
  await expect(tab).toHaveCount(0);
  await expect(content).toHaveCount(0);

  // A later click opens a fresh tab.
  await gear.click();
  await expect(tab).toHaveCount(1);
  await expect(content).toBeVisible();
});

test('ACC-CTRL-106-BOARD: the board shows two columns wide and one column narrow', async ({
  page
}) => {
  await page.setViewportSize({ width: 1400, height: 900 });
  await page.locator(GEAR).click();
  const board = page.locator(BOARD);
  await expect(board).toBeVisible();
  const columns = () =>
    board.evaluate(
      node => getComputedStyle(node).gridTemplateColumns.split(' ').length
    );
  await expect.poll(columns).toBe(2);

  await page.setViewportSize({ width: 700, height: 900 });
  await expect.poll(columns).toBe(1);
});

test('ACC-CTRL-100-SUMMARY: the Audio system card states capture off and on, playback and where captured audio goes', async ({
  page
}) => {
  const content = page.locator(SETTINGS_TAB);
  const row = (name: string) => content.locator(`[data-vc-summary="${name}"]`);
  await page.locator(GEAR).click();
  await expect(
    content.locator('.jp-AudioSettings-cardHeader').first()
  ).toHaveText('Audio system');
  await expect(row('microphone')).toHaveText('Not capturing');
  // The runner holds no speaker FIFO, as CI holds none: the open card follows the sink.
  await expect(row('audioSystem')).toHaveText('Unavailable');
  await expect(row('audioSystem')).toHaveClass(/jp-AudioSettings-value-bad/);
  const speaker = path.join(
    path.dirname(process.env.VOICE_TEST_SINK!),
    'speaker.fifo'
  );
  await expect(row('playback')).toHaveText('Audio output is unavailable');
  expect(spawnSync('mkfifo', [speaker]).status).toBe(0);
  const toggle = () =>
    page.evaluate(() =>
      (window as any).jupyterapp.commands.execute('audio:toggle')
    );
  try {
    await expect(row('playback')).toHaveText('Nothing playing', {
      timeout: 10000
    });
    await expect(row('audioSystem')).toHaveText('Ready');
    await expect(row('audioSystem')).toHaveClass(/jp-AudioSettings-value-ok/);

    await toggle();
    await expect(row('microphone')).toHaveText('Capturing', {
      timeout: 15000
    });
    await expect(row('audioSystem')).toHaveText('In use');
    await toggle();
    await expect(row('microphone')).toHaveText('Not capturing');
    await expect(row('audioSystem')).toHaveText('Ready');
  } finally {
    fs.unlinkSync(speaker);
  }
  await expect(row('delivery')).toHaveText(process.env.VOICE_TEST_SINK!);
  // The Audio system card is a summary only: it holds no control.
  await expect(
    content
      .locator('.jp-AudioSettings-card')
      .first()
      .locator('input, select, button, a')
  ).toHaveCount(0);
});

test('ACC-CTRL-101-CARDS: with no extension that adds a card, the board shows the Panel cards empty card', async ({
  page
}) => {
  const content = page.locator(SETTINGS_TAB);
  await page.locator(GEAR).click();
  const empty = page.locator(EMPTY_CARD);
  await expect(empty).toBeVisible();
  await expect(empty.locator('.jp-AudioSettings-empty')).toHaveText(
    'No cards from other extensions.'
  );
  // "card-missing" names a card no extension makes, as after its extension is disabled.
  const absent = content.locator(
    '.jp-AudioSettings-cards > :not(.jp-AudioSettings-card)'
  );
  await expect(absent).toHaveCount(1);
  await expect(absent).toBeHidden();
});

test('ACC-CTRL-102-LIVECOLOR: the streaming microphone takes --jp-Audio-live-color in the light and the dark theme', async ({
  page
}) => {
  const pill = page.locator(PILL);
  const toggle = () =>
    page.evaluate(() =>
      (window as any).jupyterapp.commands.execute('audio:toggle')
    );
  // The property as written, its computed colour and the microphone's.
  const colours = async () => {
    await page.evaluate(async () => {
      await document.fonts.ready;
      await new Promise(resolve =>
        requestAnimationFrame(() => requestAnimationFrame(resolve))
      );
    });
    return pill.evaluate(node => {
      const probe = document.body.appendChild(document.createElement('span'));
      probe.style.color = 'var(--jp-Audio-live-color)';
      const live = getComputedStyle(probe).color;
      probe.remove();
      return {
        defined: getComputedStyle(document.documentElement)
          .getPropertyValue('--jp-Audio-live-color')
          .trim(),
        live,
        mic: getComputedStyle(node.querySelector('[data-vc-control="mic"]')!)
          .color
      };
    });
  };
  await toggle();
  await expect(pill).toHaveAttribute('data-vc-state', 'streaming', {
    timeout: 15000
  });

  await page.theme.setLightTheme();
  expect(await colours()).toEqual({
    defined: '#347443',
    live: 'rgb(52, 116, 67)',
    mic: 'rgb(52, 116, 67)'
  });
  await page.theme.setDarkTheme();
  expect(await colours()).toEqual({
    defined: '#6dbd81',
    live: 'rgb(109, 189, 129)',
    mic: 'rgb(109, 189, 129)'
  });
  // The microphone rule reads the property: another value on :root repaints it, in the dark
  // and the light theme.
  await page.evaluate(() =>
    document.documentElement.style.setProperty(
      '--jp-Audio-live-color',
      'rgb(1, 2, 3)'
    )
  );
  expect(await colours()).toMatchObject({
    mic: 'rgb(1, 2, 3)'
  });
  await page.theme.setLightTheme();
  expect(await colours()).toMatchObject({
    mic: 'rgb(1, 2, 3)'
  });
  await toggle();
});

test.describe('ACC-CTRL-130-STOP-RED', () => {
  // The player route must answer the widget's first status request: install it before the goto.
  test.use({ autoGoto: false });

  test('ACC-CTRL-130-STOP-RED: the stop face and the pause glyph take the stop red in both themes, and the tint clears on pause and stop', async ({
    page,
    baseURL
  }) => {
    // One player state behind the route; a click's own response applies it at once, so no
    // assertion waits on the 2 s status poll.
    let mode: 'playing' | 'paused' | 'idle' = 'playing';
    await page.route(/\/jupyterlab-audio-extension\/player/, async route => {
      const action = route.request().postDataJSON().action;
      if (action === 'pause') {
        mode = 'paused';
      } else if (action === 'resume') {
        mode = 'playing';
      } else if (action === 'stop') {
        mode = 'idle';
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          paused: mode === 'paused',
          playing: mode === 'idle' ? [] : [{ id: 1 }],
          queue: [],
          sink: { state: 'ready' }
        })
      });
    });

    const pill = page.locator(PILL);
    const play = pill.locator('[data-vc-control="play"]');
    const pause = pill.locator('[data-vc-control="pause"]');
    await page.goto(`${baseURL}/lab`);
    // The widget sets data-vc-player from the mocked route's first status response.
    await expect(pill).toHaveAttribute('data-vc-player', 'playing');

    // The property as written, its computed colour, the two palette colours and both
    // controls' glyph colours.
    const colours = () =>
      pill.evaluate(node => {
        const probe = (property: string): string => {
          const span = document.body.appendChild(
            document.createElement('span')
          );
          span.style.color = `var(${property})`;
          const colour = getComputedStyle(span).color;
          span.remove();
          return colour;
        };
        const face = node.querySelector(
          '[data-vc-control="play"]'
        ) as HTMLElement;
        return {
          stop: probe('--jp-Audio-stop-color'),
          font1: probe('--jp-ui-font-color1'),
          font2: probe('--jp-ui-font-color2'),
          face: getComputedStyle(face).color,
          faceName: face.dataset.vcFace,
          pause: getComputedStyle(
            node.querySelector('[data-vc-control="pause"]')!
          ).color
        };
      });

    await page.theme.setDarkTheme();
    const dark = await colours();
    expect(dark).toMatchObject({
      stop: 'rgb(229, 149, 149)',
      face: 'rgb(229, 149, 149)',
      faceName: 'stop',
      pause: 'rgb(229, 149, 149)'
    });
    expect(dark.face).not.toBe(dark.font1);
    expect(dark.pause).not.toBe(dark.font1);

    await page.theme.setLightTheme();
    const light = await colours();
    expect(light).toMatchObject({
      stop: 'rgb(163, 58, 58)',
      face: 'rgb(163, 58, 58)',
      faceName: 'stop',
      pause: 'rgb(163, 58, 58)'
    });
    expect(light.face).not.toBe(light.font1);
    expect(light.pause).not.toBe(light.font1);

    await pause.click();
    await expect(pill).toHaveAttribute('data-vc-player', 'paused');
    await expect(pause).toBeDisabled();
    const paused = await colours();
    expect(paused.faceName).toBe('play');
    expect(paused.face).toBe(paused.font1);
    expect(paused.pause).toBe(paused.font2);
    expect(paused.face).not.toBe(paused.stop);
    expect(paused.pause).not.toBe(paused.stop);

    await play.click();
    await expect(pill).toHaveAttribute('data-vc-player', 'playing');
    await expect(pause).toBeEnabled();
    const resumed = await colours();
    expect(resumed.face).toBe(resumed.stop);
    expect(resumed.pause).toBe(resumed.stop);

    await play.click();
    await expect(pill).toHaveAttribute('data-vc-player', 'idle');
    const stopped = await colours();
    expect(stopped.faceName).toBe('play');
    expect(stopped.face).toBe(stopped.font2);
    expect(stopped.pause).toBe(stopped.font2);
    expect(stopped.face).not.toBe(stopped.stop);
    expect(stopped.pause).not.toBe(stopped.stop);
  });
});

test.describe('ACC-CTRL-133-IDLE-CROSS/134-QUEUE-PLAY', () => {
  // The player route must answer the widget's first status request: install it before the goto.
  test.use({ autoGoto: false });

  test('ACC-CTRL-133-IDLE-CROSS/134-QUEUE-PLAY: play and pause are crossed and disabled only with nothing playing, paused or queued; a stopped queue keeps play enabled and a click starts it', async ({
    page,
    baseURL
  }) => {
    // One player behind the route: file a plays and file b waits in the queue. A click's own
    // response applies the new state at once, so no assertion waits on the 2 s status poll.
    let playing = ['a'];
    let queue = ['b'];
    let paused = false;
    const actions: string[] = [];
    await page.route(/\/jupyterlab-audio-extension\/player/, async route => {
      const action = route.request().postDataJSON().action;
      if (action !== 'status') {
        actions.push(action);
      }
      if (action === 'pause') {
        paused = true;
      } else if (action === 'resume') {
        paused = false;
        // As Player.resume: with nothing playing, the queue head starts.
        if (playing.length === 0 && queue.length > 0) {
          playing = queue.slice(0, 1);
          queue = queue.slice(1);
        }
      } else if (action === 'stop') {
        paused = false;
        playing = [];
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          paused,
          playing: playing.map(id => ({ id })),
          queue: queue.map(id => ({ id })),
          sink: { state: 'ready' }
        })
      });
    });

    const pill = page.locator(PILL);
    const play = pill.locator('[data-vc-control="play"]');
    const pause = pill.locator('[data-vc-control="pause"]');
    // Per control: no cross, or whether the cutout takes the pill fill and the slash the
    // control's own colour. One evaluate, so no status poll lands between the reads.
    const crosses = () =>
      pill.evaluate(node => {
        const fill = getComputedStyle(node).backgroundColor;
        const read = (name: string) => {
          const el = node.querySelector(`[data-vc-control="${name}"]`)!;
          const after = getComputedStyle(el, '::after');
          if (after.content === 'none') {
            return false;
          }
          return {
            cutout: getComputedStyle(el, '::before').backgroundColor === fill,
            slash: after.backgroundColor === getComputedStyle(el).color
          };
        };
        return {
          mic: read('mic'),
          play: read('play'),
          pause: read('pause'),
          gear: read('gear')
        };
      });
    const none = { mic: false, play: false, pause: false, gear: false };

    await page.goto(`${baseURL}/lab`);
    // The widget sets data-vc-player from the mocked route's first status response.
    await expect(pill).toHaveAttribute('data-vc-player', 'playing');
    expect(await crosses()).toEqual(none);

    await pause.click();
    await expect(pill).toHaveAttribute('data-vc-player', 'paused');
    await expect(pause).toBeDisabled();
    expect(await crosses()).toEqual(none);

    await play.click();
    await expect(pill).toHaveAttribute('data-vc-player', 'playing');

    // A stop leaves b queued: play starts it, pause has nothing to pause, neither is crossed.
    await play.click();
    await expect(pill).toHaveAttribute('data-vc-player', 'queued');
    await expect(play).toBeEnabled();
    await expect(play).toHaveAttribute('data-vc-face', 'play');
    await expect(play).toHaveAttribute('title', 'Play');
    await expect(pause).toBeDisabled();
    expect(await crosses()).toEqual(none);

    await play.click();
    await expect(pill).toHaveAttribute('data-vc-player', 'playing');
    expect(actions).toEqual(['pause', 'resume', 'stop', 'resume']);

    // Nothing playing, paused or queued: play and pause are disabled and crossed.
    await play.click();
    await expect(pill).toHaveAttribute('data-vc-player', 'idle');
    await expect(play).toBeDisabled();
    await expect(pause).toBeDisabled();
    expect(await crosses()).toEqual({
      mic: false,
      play: { cutout: true, slash: true },
      pause: { cutout: true, slash: true },
      gear: false
    });
  });
});

test.describe('no extension fills the slot', () => {
  // The pill of a lab without dictation: no user "toolbar" setting, and the runner holds no
  // enabled extension that lists an item under "AudioStatus".
  test.use({ mockSettings: { ...galata.DEFAULT_SETTINGS } });

  test('ACC-STATUS-37-UNINSTALLED/ACC-CTRL-131-NO-LAMP: without the dictation frontend the pill holds microphone, play, pause and gear, no lamp, no dictation button and no divider for it', async ({
    page
  }) => {
    const pill = page.locator(PILL);
    await expect(page.locator(GEAR)).toBeVisible();
    await expect(
      pill.locator('[data-jp-item-name="dictation-toggle"]')
    ).toHaveCount(0);
    await expect(pill.locator('.jp-Audio-slot')).toBeHidden();
    await expect(pill.locator('.jp-Audio-lamp')).toHaveCount(0);
    // What the pill shows, left to right: one divider between two neighbours, none for the slot.
    const shown = await pill.evaluate(node =>
      Array.from(node.children)
        .filter(child => child.getBoundingClientRect().width > 0)
        .map(
          child =>
            (child as HTMLElement).dataset.vcControl ??
            child.className.split(' ')[0]
        )
    );
    expect(shown).toEqual([
      'mic',
      'jp-Audio-divider',
      'play',
      'jp-Audio-divider',
      'pause',
      'jp-Audio-divider',
      'gear'
    ]);
  });
});
