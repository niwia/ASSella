<p align="center">
  <img src="docs/public/logo.png" width="128" height="128" alt="ASSella Logo" />
</p>

<h1 align="center">ASSella</h1>

<p align="center">
  <strong>Steam depot download manager with extra goodies!</strong>
</p>

<p align="center">
  SLSsteam companion built on Qt for Linux and ARM64.
</p>

<p align="center">
  <a href="https://github.com/niwia/ASSella/releases"><img src="https://img.shields.io/github/v/tag/niwia/ASSella?label=beta&color=orange" alt="Beta Release"></a>
  <a href="https://github.com/niwia/ASSella/releases/latest"><img src="https://img.shields.io/github/v/release/niwia/ASSella?label=stable&color=brightgreen" alt="Stable Release"></a>
  <a href="https://github.com/niwia/ASSella/releases"><img src="https://img.shields.io/badge/arch-x86__64%20%7C%20arm64-blue" alt="x86_64 | ARM64"></a>
  <a href="https://github.com/niwia/ASSella/stargazers"><img src="https://img.shields.io/github/stars/niwia/ASSella?color=f4c8ab" alt="GitHub Stars"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0-blue.svg" alt="License"></a>
</p>

<p align="center">
  <a href="https://ko-fi.com/J5L022MXRU"><img src="https://ko-fi.com/img/githubbutton_sm.svg" alt="ko-fi"></a>
</p>

<p align="center">
  <a href="https://assella.pages.dev/">Visit ASSella</a> &middot;
  <a href="https://assella.pages.dev/install">How to install</a> &middot;
  <a href="https://github.com/niwia/ASSella/projects">Roadmap</a> &middot;
  <a href="https://github.com/niwia/ASSella/releases">Releases</a>
</p>

---

### Quick Install

Install ASSella directly via Konsole / terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/niwia/ASSella/beta/install.sh | bash
```

> For step-by-step installation instructions, Steam Deck setup guides, and troubleshooting, visit the official documentation at **[assella.pages.dev](https://assella.pages.dev/)**.

### Navigation background

The top navigation bar is backed by `src/res/night-sky.jpg`: a centre crop (`6000x600` → `2000x200`) with a subtle midnight-blue tint, from the ESO Milky Way panorama eso0932a by S. Brunier — [ESO/S. Brunier](https://www.eso.org/public/images/eso0932a/), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) (crop/colour edits by ASSella).

To use your own starry sky instead, place a JPEG or PNG image at `~/.local/share/ACCELA/data/navigation-background.jpg` (with `$XDG_DATA_HOME` set: `$XDG_DATA_HOME/ACCELA/data/navigation-background.jpg`, the target `get_data_file_path('navigation-background.jpg')` resolves to — a file already at `~/.local/share/ACCELA/navigation-background.jpg` is picked up first; the file name stays `.jpg` but its contents may be PNG or JPEG) and restart ASSella. Missing or unreadable files fall back to the bundled sky.
