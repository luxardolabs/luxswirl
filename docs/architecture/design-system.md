# LuxSwirl Design System

This document defines the visual design standards for ALL UI components in LuxSwirl.

## 0. DESIGN TOKENS AND THE MACRO LIBRARY

A page takes its fields, buttons, links and page parts from the macro library (`apps/backend/app/templates/web/macros/library/`), and the library draws with the tokens below and nothing else. Each token is a variable of `apps/backend/app/static/css/input.css` (`--color-surface`, as "R G B"), named in `tailwind.config.js` (`bg-surface`, `text-fg-muted`) and declared in `.luxarch.toml`. A color is changed there, once. Settings > Components shows every macro.

| Token           | Value     | What it is for, and why                                                                                                                                 |
| --------------- | --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `canvas`        | `#0a101d` | The page behind everything, and the strip a row of bars stands on. The darkest surface: depth is told by lighter surfaces, since a shadow does not show |
| `surface`       | `#141d2f` | A card, a panel, the sidebar                                                                                                                            |
| `surface-2`     | `#232f47` | A field, a table's head, the current link                                                                                                               |
| `surface-muted` | `#4e5d7a` | The tint of what is off, and the second button under the pointer                                                                                        |
| `border`        | `#2f3d58` | Every line                                                                                                                                              |
| `fg`            | `#f0f5fc` | Text: 15.3:1 on a card, 12.2:1 on `surface-2`                                                                                                           |
| `fg-muted`      | `#c8d3e4` | Quieter text and links at rest: 11.1:1 on a card, 8.8:1 on `surface-2`                                                                                  |
| `fg-subtle`     | `#9faec6` | Help text: 7.4:1 on a card, 5.9:1 on `surface-2`. No text is darker than this                                                                           |
| `accent`        | `#38bdf8` | The main button's fill, a chart's line                                                                                                                  |
| `accent-fg`     | `#061624` | The text on it: 8.5:1                                                                                                                                   |
| `accent-text`   | `#7dd3fc` | A link, the current page: 10.1:1 on a card, 8.0:1 on `surface-2`                                                                                        |
| `focus`         | `#38bdf8` | The outline of what the keyboard is on, and a ticked box: 7.8:1 on a card                                                                               |
| `success`       | `#2dd4bf` | The text and border of what turns something on, or of what worked: 9.0:1 on a card, 7.1:1 on `surface-2`                                                |
| `warning`       | `#fde047` | The same of what to be careful with, and text that asks for attention: 12.7:1 on a card, 10.1:1 on `surface-2`                                          |
| `danger`        | `#c22f1f` | The fill of a delete button                                                                                                                             |
| `danger-fg`     | `#ffffff` | The text on it: 5.6:1                                                                                                                                   |
| `danger-text`   | `#ff8b7b` | Error text and the mark of a required field: 7.4:1 on a card, 5.8:1 on `surface-2`. `danger` itself is too dark to read as text                         |

The palette is teal and coral on deep slate. The neutrals are one family. A raw hue (`text-red-400`) belongs in a macro, which names what it means; a page never writes one.

Macros of our own that add something call the library: `macros/actions.html` (a row's small buttons, and the two-click ones), `macros/choices.html` (radio buttons and a checkbox as cards), `macros/icons.html`, `macros/cards.html` (`card`, `copy_box` for a key shown once, and `notice` for a line that asks for attention).

______________________________________________________________________

## 1. STATES (how a check, an agent or a job is)

A state is said by a color, a shape and a word together, so nobody needs the color: to a reader who does not tell red from green, a tall bar is trouble and a short one is well. `macros/states.html` draws every one of them, and a name that is not a state fails the render.

| State         | Token, and its `-text` | Word                                                | Shape           | Bar            | Text on a card | Badge on a card, on `surface-2` | Bar on its strip |
| ------------- | ---------------------- | --------------------------------------------------- | --------------- | -------------- | -------------- | ------------------------------- | ---------------- |
| `up`          | `#14b8a6`, `#2dd4bf`   | Up                                                  | a triangle up   | half           | 9.0:1          | 7.0:1, 5.6:1                    | 7.6:1            |
| `degraded`    | `#eab308`, `#fde047`   | Degraded, or Late for a heartbeat whose call is due | a diamond       | three quarters | 12.7:1         | 9.5:1, 7.6:1                    | 9.9:1            |
| `down`        | `#ff5d4a`, `#ff8b7b`   | Down                                                | a triangle down | full           | 7.4:1          | 6.1:1, 4.9:1                    | 6.2:1            |
| `unknown`     | `#5b6d8c`, `#9faec6`   | Unknown, or No data                                 | a ring          | a stub         | 7.4:1          | 6.4:1, 5.2:1                    | 3.6:1            |
| `paused`      | `#3b82f6`, `#93c5fd`   | Paused, or Disabled: switched off by a person       | two bars        | none           | 9.3:1          | 7.6:1, 6.1:1                    | 5.1:1            |
| `maintenance` | `#a855f7`, `#d8b4fe`   | In maintenance                                      | a wrench        | none           | 9.5:1          | 8.0:1, 6.4:1                    | 4.8:1            |

```jinja
{% from 'macros/states.html' import state_badge, state_bars, state_frame, state_mark, state_note %}
{{ state_badge('down') }}
{{ state_badge('paused', 'Disabled', title='Switched off by hand') }}
{{ state_mark('up', title='mail-01 is up') }}
{{ state_bars(check.minute_bars, class='h-8') }}
{% call state_note('late') %}Late: its call is due{% endcall %}
<div class="rounded-lg border {{ state_frame('down') }}">…</div>
```

- `state_badge` is the word with its shape. `state_mark` is the shape alone, named for a screen reader: use it where a badge has no room, never a colored dot.
- `state_bars` draws one bar a minute and says the count of each state to a screen reader.
- A percentage of uptime takes the `-text` token of the state it stands for.
- The colors mean a state and nothing else. The type of a check, a tag or a role never has one. What an action did, or what needs a look, is `badge(variant=…)` or `notice(tone)`.
- `status_badge(status)` in `macros/status.html` takes a row's own words (`success`, `error`, `degraded`, `late`) and draws the same badge.
- Neighbors are told apart by more than hue: the text of a badge is at least 4.5:1 on its own tint, and a bar at least 3:1 on its strip (WCAG 2.2 AA). `tests/test_state_colors.py` holds both.

______________________________________________________________________

## 2. TAGS AND BADGES

Both are `macros/badges.html`'s. None of them has a state's color by chance: a state is section 1's to say.

- `tag(text, variant)` is the name of an agent, or a tag of an agent or a check: monospace, in the `info` or `neutral` variant.
- `badge(text, variant)` is anything else said about a thing. `success` is that it worked or is on, `warning` that it needs a look, `danger` that it failed or is refused, `neutral` that it is off or plain. A notification that was sent is `success`, one that failed `danger`, one held back by a rate limit `warning`.
- `check_type_badge(type)` has one look for every type, since a color says how a check is.
- `role_badge(role)` tells an administrator (purple), an editor (blue) and a viewer (gray) apart.

______________________________________________________________________

## 3. BUTTONS AND ACTIONS

```jinja
{% from 'macros/actions.html' import confirm_action, confirm_delete, icon_action %}
{% from 'macros/icons.html' import busy_icon, icon %}
{% from 'macros/library/buttons.html' import button %}
{{ button('New Report', icon=icon('plus'), hx_get=url, hx_target='#panel-container') }}
{{ button('Save', type='submit', icon=busy_icon('check')) }}
{{ icon_action('pencil-square', 'Edit', hx_get=url, hx_target='#panel-container') }}
{{ confirm_action('Revoke', icon='no-symbol', tone='danger', title='Revoke key', hx_post=url, after='reload') }}
{{ confirm_delete(url, target_id='key-' ~ key.id) }}
```

- `button` says what it means by its `variant`: `primary` is the one main action, `secondary` any other, `danger` deletes or ends access. A button is never written by hand.
- `icon_action` is a row's small square with an icon, and its `title` names it. Its `tone` is what it does: `brand` (look, change, send), `success` (run, turn on), `warning` (reset), `caution` (pause, turn off, close), `danger` (delete, revoke).
- A button that writes is held, and shows a spinner in place of its icon, until its request ends.

**What cannot be undone takes two clicks** (`confirm_action`, `confirm_delete`), and never a browser's `confirm()`. The first click arms the button: it is filled, it pulses, and its title says to click again. The second sends the request (`sendConfirmedAction` in `static/js/app.js`, which reads the button's `data-*` attributes). Left alone for 3 seconds it is at rest again. `armed_note` says what the action does besides, under the button while it is armed, which then lasts 10 seconds. No handler is written inline: the CSP refuses `on*=` attributes.

______________________________________________________________________

## 4. FIELDS

`macros/library/forms.html` draws every field with its label, its help and its error tied to it. A number field steps by any amount unless told `step=1`. A choice that needs a line of explanation is a card (`choice_cards`, `choice_card` of `macros/choices.html`).

______________________________________________________________________

## 5. CARDS

A page section sits in a card: `card()` of `macros/cards.html`, or the class `card` (`bg-surface`, a `border-border` line, `rounded-lg`, `shadow-sm`). Inside one, a smaller box is `bg-surface-2`.

______________________________________________________________________

## 6. TABLES

Every table is `data_table(columns)` of `macros/tables.html`, whose rows are the call's body. It scrolls sideways by itself where the screen is narrow, and gives each heading its `scope`. A column of figures, and the one of actions, is `'align': 'right'`, with `text-right` on its cells. The class `.table` (`static/css/input.css`) does the rest; a cell takes a class for its width or alignment alone. `pagination_controls` is the one pager.

______________________________________________________________________

## 7. SIDE PANELS

A form and a detail view slide in from the right, over the page (`panel_wrapper`, `panel_header`, `panel_content`, `panel_footer` of `macros/panels.html`); there are no modal dialogs. Escape, the close button, a click beside it and anything with `data-close-panel` close it.

______________________________________________________________________

## 8. FEEDBACK

Every action says how it went: a toast (`showToast(message, 'success' | 'error')`, `static/js/app.js`), or a message beside what was done. One that takes a while shows a spinner or what it has done so far.

______________________________________________________________________

## 9. A PHONE

At 390 px a page is one column, and nothing runs off it: `min-w-0` lets a child of a row shrink, a long name breaks (`break-words`, `break-all` for a path or a key), and a table scrolls inside its card.
