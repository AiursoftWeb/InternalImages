# Licensing Notice (Multi-Component Repository)

This repository is a multi-component Docker image build collection and is **not** governed by a single repository-wide open-source license. Different directories and bundled artifacts are subject to different licenses and upstream terms as specified below.

## Per-Directory Licensing Summary

| Path / Scope | License | Notes & Upstream Source |
|---|---|---|
| Aiursoft-authored Dockerfiles, build scripts, configuration templates, and first-party service code across this repository (excluding third-party files listed below) | **MIT License** (text below) | Copyright (c) 2026 Aiursoft |
| `CodexProxy/source/` | **MIT License** | Copyright (c) 2026 YuCreate; see [`CodexProxy/source/LICENSE`](CodexProxy/source/LICENSE) |
| `Minecraft/papermc.jar` | **GPLv3** (and upstream PaperMC / Spigot / Mojang terms) | Bundled third-party binary; **not** relicensed under MIT. Corresponding upstream PaperMC source code is available at <https://github.com/PaperMC/Paper> (provided in accordance with GPLv3 Section 6). |
| `Minecraft/Dynmap-3.6-spigot.jar` | **Apache License 2.0** | Bundled third-party plugin; **not** relicensed under MIT. Upstream source: <https://github.com/webbukkit/dynmap>. |
| `Minecraft/NoBoom-1.2.jar`, `Minecraft/NoEndermanGrief-1.14_1.0.9.jar`, `Minecraft/dungeon-now-loading-18.2-v1.19.4.zip` | Third-party upstream licenses | Bundled third-party plugins and datapack; **not** relicensed under MIT. Governed by their respective upstream authors' terms. |
| Container base image layers and runtime packages installed during `docker build` | Respective upstream licenses | Each built container image includes third-party OS and runtime packages governed by their own upstream licenses. |

---

## MIT License (Aiursoft First-Party Files Only)

The following MIT License applies **solely** to Aiursoft's original Dockerfiles, scripts, configuration files, and first-party source code authored by Aiursoft in this repository. It does **not** apply to, supersede, or relicense any third-party binaries, bundled projects, plugins, datapacks, or base image layers.

Copyright (c) 2026 Aiursoft

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
