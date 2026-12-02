Act as a senior game engine developer. Build a complete, playable 2D arcade space-shooter and asteroid-mining game titled "KEPLER DRIFT" packaged into a single, self-contained HTML file (`index.html`) with embedded CSS and vanilla JavaScript.

### 1. Packaging & Technical Constraints
- Single file only: All HTML, CSS, and JS must live inside one `index.html` file with zero external libraries, frameworks, fonts, audio files, or image URLs.
- Must run cleanly when served from any basic static web server (`python3 -m http.server`) or opened directly in a modern browser without console errors.
- Use HTML5 `<canvas>` scaled cleanly for `window.devicePixelRatio` and responsive to window resizing.
- Implement a fixed-timestep or delta-time (`dt` clamped to max `0.05s`) `requestAnimationFrame` game loop so physics and movement are frame-rate independent.

### 2. Core Gameplay & Physics
- **Player Ship:** Newtonian 2D physics with rotational thrust (`A`/`D` or `Left`/`Right`), forward thrust (`W` or `Up`), inertial drift, velocity damping, and screen-edge wrap-around.
- **Weapons & Overheat:** Primary pulse laser (`Space`) with a visible heat gauge. Firing continuously builds heat; hitting 100% triggers a 2-second weapon lockout cooldown.
- **Asteroids & Ore:** Spawn multi-sized procedural polygon asteroids that split into smaller fragments when destroyed. Large and medium asteroids drop glowing mineral crystals with slight magnetic pull when the player flies close.
- **Enemy Drones:** Starting in Wave 2, spawn autonomous hunter drones that steer toward the player using predictive lead targeting and fire telegraphed projectiles.
- **Wave Progression & Upgrades:** Clearing all asteroids and drones completes a wave and opens a brief overlay allowing the player to spend collected crystals on 1 of 3 upgrades (Thruster Power, Cooling Rate, or Magnet Radius) before launching the next wave.

### 3. Visuals & Procedural Audio
- **Vector Aesthetic:** Crisp dark-space background with a multi-layer parallax starfield, thruster particle trails, hit-stop micro-freeze on heavy impacts, subtle screen shake, and floating score/crystal popups.
- **Web Audio API Synthesizer:** Generate all sound effects procedurally using the browser's `AudioContext` (laser pew, thruster rumble, explosion noise burst, crystal pickup chime, overheat alarm) initialized cleanly on the first user interaction, plus a Mute toggle (`M`).

### 4. Game States & UI
- Implement a clean state machine: `START_SCREEN` -> `PLAYING` -> `UPGRADE_SHOP` -> `GAME_OVER`.
- Display a minimal HUD showing Score, High Score (persisted via `localStorage`), Wave number, Hull Integrity (3 hits with brief invulnerability frames after damage), Crystal count, and Weapon Heat bar.
- Output ONLY the complete, runnable `index.html` code block with no truncation or placeholder comments.
