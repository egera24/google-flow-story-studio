# Local Edit, Anti-VAE Drift & IP-Safe Composite Reference

Load this annex when repairing defects in Google Flow or handling IP-blocked scenes:

- **Root Image Rule & Lossless PNG Staging:** Never chain 2+ `flow_local_edit` passes on a `1K` image (VAE drift smears untouched faces). Cap chained `1K` edits to **1**; if a second fix is needed, branch from the clean root image with both fixes combined, or use `scripts/composite_edit.py` to alignment-register and feather-paste ONLY the edited ROI box back onto the crisp root frame. Always stage local-edit source uploads as **lossless PNG**.
- **Attach `[Source Frame] + [CHAR_Anchor]` on Face Edits:** Whenever a `flow_local_edit` touches a character's face/eyes/scars, attach BOTH the lossless PNG source and that character's canonical `CHAR_*` anchor. For wide shots with small named faces (`<60 px` head height at `1K`), prefer `2K` generation or `2K` local edit.
- **`wide_2k_crop` Local Edit 2K Download:** Explicitly select **`2K`** (`2K Original Size`) on edited stacked cards (`V2`/`V3`) so `crop_scene.py` stays `<=1.5×`.
- **Two-Stage IP-Safe Composite:** For high-IP character + non-IP character plates, split into **Stage A** (`[Plate] + [Non-IP Character]`, ~0% IP block) -> **Stage B** (local edit on Stage A + `[IP-Sensitive Character]`). Never break story continuity (e.g. lifeless characters stay lifeless) to dodge IP blocks. Use pure visual craft terms in `promptPrefix` and visual descriptors in `promptAlias`.
