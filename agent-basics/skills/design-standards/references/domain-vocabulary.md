# 分野別の設計用語

ゲーム・リアルタイム描画・音響・同期・LLMシステムの設計で見落としやすい観点を探すための用語集を示す（場面の費用と効果に合う観点を選んで使う）。

## ゲームの操作感

- coyote time（足場を離れた直後もジャンプを受け付ける猶予）、jump buffering・input buffering（少し早い入力を保持して有効にする）、ledge forgiveness、corner correction
- input tolerance: 遅い入力に猶予を持たせるか、着地前などの早い入力を保持するか（reverse coyote time）
- hitstop（命中時に動きを短く止める）、impact frame（命中の瞬間を強調する1コマ）、screen shake・trauma、feedback layering（音・画・振動を重ねる）、juice
- acceleration curves、deceleration・friction curves、air control、variable jump height、apex hang・gravity modulation
- fast fall、momentum preservation、weight・heft
- step-up・step offset、slope handling、animation cancelling、root motion、motion matching
- inverse kinematics（IK）・foot planting、procedural animation、ragdoll・active ragdoll
- animation principles（anticipation、follow-through、overshoot）、squash and stretch、easing curves
- camera lead・look-ahead、camera damping・smoothing
- haptics・rumble、adaptive triggers、aim assist・magnetism、input dead zones・response curves、turn rate・sensitivity curves
- readability・telegraphing（行動の前触れを見せて読めるようにする）

## 遊びと動機付け

- core loop、meta loop、flow、emergence、systemic design、sandbox・toybox
- variable reward、intrinsic vs extrinsic motivation、mastery curve、difficulty curve・pacing、rubber-banding（difficulty）、risk vs reward
- meaningful choice、player agency、player expression、replayability、collections・completionism、daily rhythm・day-night routines、photo mode、social presence
- discoverability・secrets、environmental storytelling、ambient life、points of interest density、weenies・landmarks（遠くから目を引いて移動を導く目印）
- golden path、breadcrumbing、teach by doing、diegetic UI（世界の中の物として示す表示）

## ゲームの画面と応答性

- minimap・compass、waypoints・markers、contextual prompts、readable text at distance、safe area・overscan
- loading masking（通路、昇降機、暗転で読み込みを隠す）

## ネットワーク同期

- client-side prediction、server reconciliation、authoritative server、cheat resistance
- entity interpolation、extrapolation・dead reckoning、rubber-banding（network）、lag compensation・rewind、rollback netcode
- tick rate、snapshot compression・delta encoding、interest management・relevancy
- jitter buffer、clock synchronization、bandwidth budget、input-to-photon latency
- fixed timestep、floating-point determinism、large-world coordinates・origin rebasing

## 音響

- spatial audio・HRTF、occlusion・obstruction、reverb zones・convolution reverb、Doppler effect
- ambience beds、randomized variation、adaptive music、音響の詳細度（audio level of detail）、sound priority・voice limiting

## 光と影

- PBR、linear colour space、HDR rendering、physically based sun and sky intensity
- global illumination、multi-bounce GI、path tracing、ray tracing、BVH・BLAS・TLAS、radiance・irradiance cache、DDGI、surfels、voxel GI、SSGI、ReSTIR
- importance sampling、next-event estimation、Russian roulette
- light probes・reflection probes、image-based lighting、area lights、IES profiles、light clustering・tiled lighting、emissive surfaces、caustics
- shadow maps、cascaded shadow maps、virtual shadow maps、ray-traced shadows、PCF・PCSS、contact shadows、shadow bias・acne・peter-panning、capsule shadows
- ambient occlusion（SSAO・GTAO・RTAO）、specular occlusion、bent normals

## 材質、反射、形状

- BRDF、GGX・microfacet、multi-scatter・energy compensation、Fresnel、粗さと金属度の設定
- clear coat、sheen、anisotropy、subsurface scattering、translucency・transmission、thin-film interference
- normal mapping、parallax occlusion mapping、displacement・tessellation、detail maps、triplanar mapping、texture bombing・anti-tiling、decals、material layering
- weathering・wear masks、wetness・puddles、snow・dust accumulation、texel density、virtual texturing、photogrammetry materials
- SSR、ray-traced・planar・glossy reflections、reflection probes・box projection、hybrid reflections
- virtualized geometry・meshlets、mesh shaders、alpha to coverage、alpha testing vs blending、order-independent transparency
- hair and fur strands、cloth simulation、skinning・blend shapes、silhouette detail、bevelled edges・edge wear

## 空気、水、自然

- atmospheric scattering、aerial perspective、volumetric fog・froxels、god rays、volumetric clouds、participating media、height fog
- rain streaks・splashes、FFT ocean、foam・whitecaps、shoreline wetness、underwater scattering・absorption、refraction
- foliage translucency、wind animation、grass blades、procedural scattering、biome・ecotope rules
- tree growth（space colonization・L-systems）、leaf litter、terrain blending、erosion・hydrology

## カメラと画像の安定

- tone mapping（ACES・AgX）、exposure・eye adaptation、colour grading・LUT、white balance、physical camera
- depth of field、bokeh、motion blur、bloom、glare、lens flare、chromatic aberration
- vignetting、film grain、sensor noise、lens distortion、halation
- TAA、TAAU・temporal upscaling、MSAA・FXAA・SMAA、ghosting、disocclusion、motion vectors、denoising（SVGF・a-trous）、specular aliasing
- mip mapping、anisotropic filtering、temporal stability・flicker、blue noise・dithering

## リアルタイム描画の性能

- frame budget、frame pacing、hitches・stutter
- draw calls、state changes、instancing・batching、GPU-driven rendering、indirect draws、overdraw
- level of detail、HLOD、impostors、culling（frustum、occlusion、distance、small-object）、HZB
- streaming、asset compression、shader precompilation・pipeline cache、shader permutations、register pressure・occupancy、async compute
- dynamic resolution・upscaling、VRS、time slicing・amortization、job system、data-oriented design・cache locality、memory pools・allocation-free frames

## 制作時の比較と試遊

- A/B captures、reference matching（目標の見た目との比較）、look development、playtesting

## LLMを使うシステムとエージェント

- context engineering、context compaction、memory management（会話をまたいで残す情報の選択）
- model routing（作業ごとにモデルを選び分ける）、semantic caching（意味の近い問い合わせの応答を再利用する）、token and latency budgets
- structured outputs、guardrails（入出力の検査）、prompt injection defense、agent sandboxing
- planner-executor pattern、multi-agent coordination、agent harness（モデルを動かす実行の枠組み）、MCP・A2A
- continuous evals、deterministic vs probabilistic execution（決定的な処理とモデルの判断の切り分け）
