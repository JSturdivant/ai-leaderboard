Act as a principal game engineer and technical artist. Build a complete, polished, playable space game titled "KEPLER DRIFT" as a single self-contained `index.html` (embedded CSS and JavaScript). Aim for the best game you can make: depth, feel and finish matter, and there is no length limit, so use as much code as the game deserves.

## Creative freedom (your call)
- Rendering and dimensionality are yours to choose: 2D canvas, 2.5D, or full 3D with WebGL. Pick what lets you build the most compelling result, and commit to a coherent art direction (palette, lighting, particle language, UI style).
- Game structure is yours to design: a score-attack arcade shooter, a roguelite run with branching upgrades, an asteroid-mining economy, or a hybrid. It must still be a game with a clear goal, escalating challenge, and an ending.
- The title is a hint: orbital mechanics should be central to how the game plays, not a gimmick (see Core mechanic).

## Hard constraints
1. One file only. No external libraries, frameworks, fonts, images, audio files or network requests. WebGL, Canvas, SVG, Web Audio, Web Workers created from Blobs, and OffscreenCanvas are all allowed.
2. It runs in a sandboxed iframe with no network and no persistent storage. `localStorage`/`sessionStorage` may throw on access: wrap every use in try/catch and fall back to in-memory state so the game never crashes or logs uncaught errors. There must be no console errors during normal play.
3. Keyboard is the primary input (arrow keys and WASD, Space, P, M, Esc, F3; the page prevents default scrolling for you). Mouse clicks may be used for menus and the Gamepad API is optional. Touchscreen input is not supported: do not implement touch controls, on-screen touch buttons or touch/pointer-touch handlers (the host page blocks touch events anyway).
4. The canvas fills the window, stays crisp on high-DPI screens, and handles window resizing mid-game without breaking the simulation or the UI.
5. Frame-rate independent simulation with a fixed timestep (accumulator) and a clamped frame delta. A hidden tab, a lost window focus or a 2-second stall must never cause a physics explosion; the game auto-pauses on blur or visibility change.
6. The simulation must be deterministic: seeded PRNG only (never `Math.random()` or `Date.now()` inside simulation code). The same seed plus the same inputs must produce the same run. Show the run's seed on the start and game-over screens, and let the player enter or re-roll it.

## Core mechanic: orbital flight
- Newtonian ship physics with rotational and forward thrust, inertia, and a limited fuel or energy resource that makes efficient flying matter.
- The play area contains gravity wells (planets, stars, black holes, or your own invention) that attract the ship, asteroids, drones and projectiles alike, using a consistent force law that you document in a code comment.
- A trajectory predictor draws the ship's projected path under current velocity and gravity, and it must visibly bend around wells.
- At least one mechanic rewards skilled orbital play (for example slingshot speed boosts, orbit-locked mining, or a gravity-assisted weapon).

## Gameplay requirements
- Weapons: at least two distinct weapon types with different handling, one with a heat or ammo constraint that is shown clearly and has a lockout or reload penalty.
- Hazards and resources: procedurally generated asteroids that fragment realistically, and collectible resources with a magnet-pull mechanic.
- Enemies: at least three genuinely different AI behaviours (for example a hunter using predictive lead targeting, a mine-layer or area-denial unit, and a flocking swarm), each with telegraphed attacks so the player can read and react to them.
- A boss encounter with at least three distinct phases, at a milestone wave.
- Progression: waves or sectors with escalating difficulty, a between-wave upgrade shop with at least six upgrades (including at least one that interacts with another upgrade), and balanced economy numbers (the first run should be winnable with decent play and the shop choices should matter).
- A real ending: a victory screen after the final milestone, and a defeat screen. Both show run statistics (score, accuracy, time, resources, best orbit bonus) and the top-5 local scores.
- Game states form a clean state machine: START_SCREEN, PLAYING, PAUSED, UPGRADE_SHOP, GAME_OVER, VICTORY. Pause with P or Esc.
- Onboarding: a short interactive or on-screen tutorial that explains the controls and the gravity mechanic without blocking experienced players.

## Feel, audio and accessibility
- Game feel: particle effects, screen shake, hit-stop on heavy impacts, thruster trails, floating score popups, and smooth camera behaviour. Performance target: 60 fps with at least 400 live entities and particles, using object pooling or an equivalent allocation-free hot path and a spatial partition (grid, quadtree or similar) for collisions. Add an FPS/entity counter toggled with F3.
- Audio: all sound is synthesised with the Web Audio API (weapons, thrusters, impacts, pickups, alarms, UI) plus a simple generative music layer that reacts to intensity. Create the AudioContext on the first user gesture, and provide master volume and mute (M) controls.
- Accessibility: a reduced-motion/screen-shake toggle, a colour-blind-safe palette option, readable HUD text at any window size, and every critical alert communicated by more than colour alone.

## Required test hook (the game will be checked automatically)
Expose `window.KEPLER` with exactly this interface:
```
window.KEPLER = {
  version: 1,
  start(seed),            // begin a new run immediately with the given integer seed (skips the start screen)
  advance(seconds),       // run the simulation forward by that much game time in fixed steps, with no waiting and no rendering required
  input(name, down),      // name is one of "left","right","thrust","fire","altfire","pause"; down is true or false
  getState(),             // returns a plain JSON-serialisable object, fields below
}
getState() -> {
  mode,                   // "START_SCREEN" | "PLAYING" | "PAUSED" | "UPGRADE_SHOP" | "GAME_OVER" | "VICTORY"
  seed, time, score, wave, hull, resources,
  heat,                   // 0..1 for the heat/ammo-constrained weapon
  fuel,                   // 0..1
  fps,
  ship: { x, y, z, vx, vy, vz, angle },   // use 0 for axes your game does not have
  counts: { asteroids, enemies, projectiles, particles, pickups, wells }
}
```
With the same seed and the same call sequence, `getState()` must return identical JSON on every run.

## Output
Reply with only the complete `index.html` inside a single code block: no commentary before or after, no truncation, and no placeholder comments such as "add the rest here". Every feature listed above must actually be implemented.
