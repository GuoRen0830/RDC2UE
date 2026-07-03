# RDC2UE

RDC2UE 用于将 RenderDoc 捕获帧中的 DrawCall 范围导出，并在 Unreal Engine 中重建场景 Mesh 与材质，目前仅支持《三角洲行动》重建。

本工具包含两个部分：

- `RDC2UEExporter`：RenderDoc 侧导出插件，用于导出 Mesh、纹理、buffers 、Shader 转写结果和 `scene.json`。
- `RDC2UEImporter`：UE4 编辑器插件，用于读取导出目录中的 `scene.json`，并在 UE 中创建 StaticMesh、Texture、Material 和场景实例。

---

## 1. 插件安装

### 1.1 RenderDoc Exporter

在 RenderDoc 的用户扩展目录下新建文件夹 `RDC2UE`，然后将仓库中 `RDC2UEExporter` 目录下的所有文件复制进去。

最终目录应类似：

```text
%APPDATA%\qrenderdoc\extensions\RDC2UE\
├─ extension.json
├─ __init__.py
├─ cmd_Decompiler.exe
├─ spirv-cross.exe
├─ rdc2ue_converter.py
├─ rdc2ue_converter_common.py
├─ rdc2ue_converter_pc.py
├─ rdc2ue_converter_mobile.py
├─ rdc2ue_exporter.py
└─ ...
```

启动 RenderDoc，导入插件后，菜单栏中应出现：
```text
Tools > RDC2UE > Export Scene...
```

### 1.2 UE Importer
将仓库中的 `RDC2UEImporter` 目录复制到 UE 工程的 `Plugins` 目录下。

例如：

```text
YourUEProject/
├─ YourUEProject.uproject
└─ Plugins/
   └─ RDC2UEImporter/
      ├─ RDC2UEImporter.uplugin
      ├─ Resources/
      └─ Source/
```

启动 UE 编辑器后，菜单栏中应出现：
```text
Window > RDC2UE > Import RDC2UE Scene...
```

## 2. 重建流程
### 2.1 RenderDoc 侧导出

打开 `RDC2UE Exporter` 窗口，填写以下导出参数：

| 参数 | 说明 |
| --- | --- |
| `Start EventId` | 导出范围的起始 EventId |
| `End EventId` | 导出范围的结束 EventId |
| `Output Directory` | 导出结果保存目录 |
| `Platform` | 选择 `PC` 或 `Mobile` |
| `Manual ViewProj Matrix` | 是否手动输入 VP 矩阵 |

#### PC 场景导出
PC 平台默认会尝试自动识别 VP 矩阵。一般情况下不需要勾选 `Manual ViewProj Matrix`。如果自动识别失败，或者导入 UE 后 Mesh 位置明显错误，可以勾选 `Manual ViewProj Matrix`，手动输入 4x4 ViewProj 矩阵。

#### Mobile 场景导出
Mobile 平台需要勾选 `Manual ViewProj Matrix`，并手动输入 ViewProj 矩阵。矩阵输入格式为 4 行 4 列，例如：
```text
m00 m01 m02 m03
m10 m11 m12 m13
m20 m21 m22 m23
m30 m31 m32 m33
```

导出完成后，控制台会输出统计日志：
```text
[RDC2UE]导出完成：mesh=xxx material=xxx texture=xxx uniqueshader=xxx meshOnly=xxx failed=xxx
```

### 2.2 中间结果
导出完成后，`Output Directory` 下会生成一个范围目录。

导出目录示例：

```text
pc_range_100_200/
├─ scene.json
├─ rdc2ue_export_log.txt
├─ meshes/
├─ materials/
├─ textures/
├─ shaders/
└─ data/
```

其中 `scene.json` 是 UE 导入时需要选择的主文件。

### 2.3 UE 侧导入
UE 中新建一个默认关卡，删去初始 mesh 后再进行导入。在插件弹出的文件选择窗口中，选择 RenderDoc 导出目录中的 `scene.json`执行导入。

导入完成后，会输出统计日志：
```text
[RDC2UE] Import finished. draws=成功数/失败数 materials=已创建材质数/无材质数 wired=已连线材质数 unwired=未连线材质数 instances=成功实例数/失败实例数
```

资产会生成到：
```text
/Game/RDC2UE/<导出目录名>/
├─ Meshes/
├─ Textures/
├─ DataTextures/
└─ Materials/
   ├─ Masters/
   └─ Instances/
```

## 3. 注意事项
### 3.1 导出范围
PC 端目前仅支持导出 BasePass（7 Targets + Depth） ；Mobile 端仅支持导出普通颜色 Pass（1 Targets + Depth）。

### 3.2 VP矩阵
Mobile 端目前要求手动输入 ViewProj 矩阵，具体 ViewProj 矩阵可以人工分析场景中任一 Vertex Shader ，查找相应 constant buffer 获取。

### 3.3 双端材质重建差异
PC 端导出的材质使用正常光照模型，材质会连接 BaseColor、Normal、Roughness、Metallic、Specular 属性，导入 UE 后可以在场景光照下查看重建效果。
Mobile 端导出的材质使用不受光模型（Unlit），颜色主要为原 shader 中受光前的颜色结果，不受 UE 场景灯光影响。
PC 与 Mobile 双端都会尝试导出遮罩材质，但目前遮罩值为固定近似值，因此植被、透明边缘等材质的裁剪效果可能与原场景存在一定差异。

### 3.4 部分重建失败
如果某些 Shader 使用了暂不支持的路径，例如复杂虚拟纹理、特殊 Buffer、特殊 Load 路径等，工具可能会创建未连线材质或仅导入 Mesh。
这种情况下，Mesh 仍会尽量导入，具体原因可查看：

```text
rdc2ue_export_log.txt
rdc2ue_import_log.txt
```

### 3.5 PC 重建 DBuffer 处理
PC 平台默认自动检查并替换屏幕空间 DBuffer 贴图，如果导出侧提示替换失败，需要人工替换导出的三张 DBuffer 贴图为中性化贴图（纯黑纹理替换颜色贴图或者灰色纹理替换法线贴图）。
