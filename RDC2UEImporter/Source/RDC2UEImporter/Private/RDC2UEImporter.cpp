// 场景导入流程实现：按阶段导入资源、创建材质并生成场景实例。

#include "RDC2UEImporter.h"

#include "RdcAssetUtils.h"
#include "RdcDataTextureImporter.h"
#include "RdcExportReader.h"
#include "RdcLevelSpawner.h"
#include "RdcMaterialBuilder.h"
#include "RdcStaticMeshBuilder.h"
#include "RdcTextureImporter.h"

#include "Containers/Ticker.h"
#include "DesktopPlatformModule.h"
#include "Editor.h"
#include "Framework/MultiBox/MultiBoxBuilder.h"
#include "Framework/MultiBox/MultiBoxExtender.h"
#include "IDesktopPlatform.h"
#include "LevelEditor.h"
#include "Materials/MaterialInstanceConstant.h"
#include "Misc/Paths.h"
#include "Misc/FileHelper.h"
#include "Modules/ModuleManager.h"

#define LOCTEXT_NAMESPACE "FRDC2UEImporterModule"

DEFINE_LOG_CATEGORY_STATIC(LogRDC2UEImporter, Log, All);


// ============================================================================
// 私有工具与输入校验
// ============================================================================

namespace RdcSceneImportPrivate
{
	// 规范化路径片段名称。
	static FString SanitizePathSegment(FString Value)
	{
		return RdcAssetUtils::SanitizeName(MoveTemp(Value), TEXT("Export"));
	}

	// 检查材质所需输入是否齐全。
	static bool HasAllRequiredInputs(
		const FRdcMaterialDesc& MaterialDesc,
		FString& OutError
	)
	{
		TSet<int32> TextureSlots;
		for (const FRdcTextureSlotDesc& Desc : MaterialDesc.Textures)
		{
			TextureSlots.Add(Desc.Slot);
		}
		for (const FRdcLayoutTextureDesc& Desc : MaterialDesc.Layout.Textures)
		{
			if (!TextureSlots.Contains(Desc.Slot))
			{
				OutError = FString::Printf(TEXT("missing texture T%d"), Desc.Slot);
				return false;
			}
		}

		TSet<int32> ConstantBufferSlots;
		for (const FRdcConstantBufferDesc& Desc : MaterialDesc.ConstantBuffers)
		{
			ConstantBufferSlots.Add(Desc.Slot);
		}
		for (const int32 Slot : MaterialDesc.Layout.ConstantBufferSlots)
		{
			if (!ConstantBufferSlots.Contains(Slot))
			{
				OutError = FString::Printf(TEXT("missing constant buffer b%d"), Slot);
				return false;
			}
		}

		TSet<int32> BufferSlots;
		for (const FRdcBufferDataDesc& Desc : MaterialDesc.Buffers)
		{
			BufferSlots.Add(Desc.Slot);
		}
		for (const FRdcLayoutBufferDesc& Desc : MaterialDesc.Layout.Buffers)
		{
			if (!BufferSlots.Contains(Desc.Slot))
			{
				OutError = FString::Printf(TEXT("missing buffer T%dData"), Desc.Slot);
				return false;
			}
		}
		return true;
	}
}


// ============================================================================
// 导入日志
// ============================================================================

// 重置导入日志缓存。
void FRDC2UEImporterModule::ResetImportLog(const FString& SceneDir)
{
	ImportLogLines.Reset();
	ImportLogPath = FPaths::Combine(SceneDir, TEXT("rdc2ue_import_log.txt"));
}

// 把导入日志写入导出目录。
void FRDC2UEImporterModule::WriteImportLogFile() const
{
	if (ImportLogPath.IsEmpty())
	{
		return;
	}

	FString Text = FString::Join(ImportLogLines, TEXT("\n"));
	if (!Text.IsEmpty())
	{
		Text += TEXT("\n");
	}
	FFileHelper::SaveStringToFile(
		Text,
		*ImportLogPath,
		FFileHelper::EEncodingOptions::ForceUTF8WithoutBOM
	);
}

// 记录一条导入日志。
void FRDC2UEImporterModule::ImportLog(
	const FString& Message,
	ELogVerbosity::Type Verbosity
)
{
	ImportLogLines.Add(Message);
	if (Verbosity == ELogVerbosity::Warning)
	{
		UE_LOG(LogRDC2UEImporter, Warning, TEXT("%s"), *Message);
	}
	else
	{
		UE_LOG(LogRDC2UEImporter, Log, TEXT("%s"), *Message);
	}
}


// ============================================================================
// 模块生命周期与菜单入口
// ============================================================================

// 注册插件模块和菜单入口。
void FRDC2UEImporterModule::StartupModule()
{
	FLevelEditorModule& LevelEditor =
		FModuleManager::LoadModuleChecked<FLevelEditorModule>(TEXT("LevelEditor"));

	MenuExtender = MakeShared<FExtender>();
	MenuExtender->AddMenuExtension(
		TEXT("WindowLayout"),
		EExtensionHook::After,
		nullptr,
		FMenuExtensionDelegate::CreateRaw(
			this,
			&FRDC2UEImporterModule::AddMenuExtension
		)
	);
	LevelEditor.GetMenuExtensibilityManager()->AddExtender(MenuExtender);
}

// 清理插件模块和菜单入口。
void FRDC2UEImporterModule::ShutdownModule()
{
	StopSceneImport();

	if (FModuleManager::Get().IsModuleLoaded(TEXT("LevelEditor")) &&
		MenuExtender.IsValid())
	{
		FLevelEditorModule& LevelEditor =
			FModuleManager::GetModuleChecked<FLevelEditorModule>(TEXT("LevelEditor"));
		LevelEditor.GetMenuExtensibilityManager()->RemoveExtender(MenuExtender);
	}
	MenuExtender.Reset();
}

// 添加 RDC2UE 导入菜单项。
void FRDC2UEImporterModule::AddMenuExtension(FMenuBuilder& MenuBuilder)
{
	MenuBuilder.BeginSection(TEXT("RDC2UE"), LOCTEXT("RDC2UESection", "RDC2UE"));
	MenuBuilder.AddMenuEntry(
		LOCTEXT("ImportScene", "Import RDC2UE Scene..."),
		LOCTEXT(
			"ImportSceneTooltip",
			"Import every mesh and attach reconstructed materials when available."
		),
		FSlateIcon(),
		FUIAction(FExecuteAction::CreateRaw(
			this,
			&FRDC2UEImporterModule::OnImportSceneClicked
		))
	);
	MenuBuilder.EndSection();
}

// 响应导入菜单点击事件。
void FRDC2UEImporterModule::OnImportSceneClicked()
{
	FString ScenePath;
	if (!OpenSceneFileDialog(ScenePath))
	{
		return;
	}

	ResetImportLog(FPaths::GetPath(ScenePath));

	FRdcSceneDesc SceneDesc;
	if (!FRdcExportReader::ReadSceneJson(ScenePath, SceneDesc))
	{
		ImportLog(TEXT("[RDC2UE] Failed to read scene"), ELogVerbosity::Warning);
		WriteImportLogFile();
		return;
	}
	StartSceneImport(SceneDesc);
}


// ============================================================================
// scene.json 文件选择
// ============================================================================

// 打开 scene.json 文件选择窗口。
bool FRDC2UEImporterModule::OpenSceneFileDialog(FString& OutScenePath)
{
	IDesktopPlatform* DesktopPlatform = FDesktopPlatformModule::Get();
	if (DesktopPlatform == nullptr)
	{
		return false;
	}

	TArray<FString> SelectedFiles;
	if (!DesktopPlatform->OpenFileDialog(
		nullptr,
		TEXT("Select RDC2UE scene.json"),
		FPaths::ProjectDir(),
		TEXT("scene.json"),
		TEXT("JSON files (*.json)|*.json|All files (*.*)|*.*"),
		EFileDialogFlags::None,
		SelectedFiles
	) || SelectedFiles.Num() == 0)
	{
		return false;
	}

	OutScenePath = SelectedFiles[0];
	return true;
}

// ============================================================================
// 分帧导入任务生命周期
// ============================================================================

// 初始化场景导入任务。
void FRDC2UEImporterModule::StartSceneImport(const FRdcSceneDesc& SceneDesc)
{
	using namespace RdcSceneImportPrivate;

	StopSceneImport();
	ResetImportLog(SceneDesc.SceneDir);
	if (SceneDesc.Draws.Num() == 0)
	{
		ImportLog(TEXT("[RDC2UE] Scene has no draws"), ELogVerbosity::Warning);
		WriteImportLogFile();
		return;
	}

	ImportSceneDesc = SceneDesc;
	ResetStatistics();
	ResetCurrentDraw();
	CurrentDrawIndex = 0;
	ImportStage = ESceneImportStage::LoadDraw;

	const FString RangeName = SanitizePathSegment(
		FPaths::GetCleanFilename(ImportSceneDesc.SceneDir)
	);
	const FString AssetRoot = FString::Printf(
		TEXT("/Game/RDC2UE/%s"),
		*RangeName
	);

	MeshAssetRootPath = AssetRoot + TEXT("/Meshes");
	TextureAssetRootPath = AssetRoot + TEXT("/Textures");
	DataTextureAssetRootPath = AssetRoot + TEXT("/DataTextures");
	MasterMaterialAssetRootPath = AssetRoot + TEXT("/Materials/Masters");
	MaterialInstanceAssetRootPath = AssetRoot + TEXT("/Materials/Instances");
	OutlinerRootFolder = FString::Printf(TEXT("RDC2UE/%s"), *RangeName);

	TextureImporter = MakeShared<FRdcTextureImporter>(TextureAssetRootPath);
	DataTextureImporter = MakeShared<FRdcDataTextureImporter>(DataTextureAssetRootPath);
	MaterialBuilder = MakeShared<FRdcMaterialBuilder>(
		MasterMaterialAssetRootPath,
		MaterialInstanceAssetRootPath
	);

	ImportTickerHandle = FTicker::GetCoreTicker().AddTicker(
		FTickerDelegate::CreateRaw(this, &FRDC2UEImporterModule::TickSceneImport),
		ImportTickInterval
	);

	ImportLog(TEXT("[RDC2UE] Import started."));
}


// 停止当前场景导入任务。
void FRDC2UEImporterModule::StopSceneImport()
{
	if (ImportTickerHandle.IsValid())
	{
		FTicker::GetCoreTicker().RemoveTicker(ImportTickerHandle);
		ImportTickerHandle.Reset();
	}

	if (TextureImporter.IsValid()) TextureImporter->ResetCache();
	if (DataTextureImporter.IsValid()) DataTextureImporter->ResetCache();
	if (MaterialBuilder.IsValid()) MaterialBuilder->ResetCache();

	TextureImporter.Reset();
	DataTextureImporter.Reset();
	MaterialBuilder.Reset();
	ImportSceneDesc = FRdcSceneDesc();
	ResetCurrentDraw();
	ResetStatistics();
	CurrentDrawIndex = 0;
	ImportStage = ESceneImportStage::LoadDraw;
}

// ============================================================================
// 导入状态机
// ============================================================================

// 按 Tick 推进分批导入。
bool FRDC2UEImporterModule::TickSceneImport(float DeltaTime)
{
	(void)DeltaTime;

	// 一帧内尽量多推进，用满时间预算或遇到需等待的阶段就让出，保证编辑器可响应。
	const double Deadline = FPlatformTime::Seconds() + FrameTimeBudgetSeconds;
	do
	{
		if (CurrentDrawIndex >= ImportSceneDesc.Draws.Num())
		{
			return FinishSceneImport();
		}

		if (StepSceneImport() == EImportStep::Yield)
		{
			return true;
		}
	}
	while (FPlatformTime::Seconds() < Deadline);

	return true;
}

// 执行一次导入状态机步骤。
FRDC2UEImporterModule::EImportStep FRDC2UEImporterModule::StepSceneImport()
{
	switch (ImportStage)
	{
	case ESceneImportStage::LoadDraw:
		LoadCurrentDraw();
		break;
	case ESceneImportStage::ImportTexture:
		ImportCurrentTexture();
		break;
	case ESceneImportStage::ImportConstantBuffer:
		ImportCurrentConstantBuffer();
		break;
	case ESceneImportStage::ImportBufferData:
		ImportCurrentBufferData();
		break;
	case ESceneImportStage::EnsureMasterMaterial:
		EnsureCurrentMasterMaterial();
		break;
	case ESceneImportStage::EnsureMaterialInstance:
		EnsureCurrentMaterialInstance();
		break;
	case ESceneImportStage::BuildInstance:
	{
		UWorld* World = GEditor != nullptr
			? GEditor->GetEditorWorldContext().World()
			: nullptr;
		if (World == nullptr)
		{
			// 编辑器世界尚未就绪，下帧再试。
			return EImportStep::Yield;
		}
		BuildCurrentInstance(World);
		break;
	}
	}

	return EImportStep::Continue;
}


// ============================================================================
// 当前 draw 数据加载
// ============================================================================

// 读取当前 draw 的 mesh 和材质描述。
bool FRDC2UEImporterModule::LoadCurrentDraw()
{
	ResetCurrentDraw();
	const FRdcDrawDesc& Draw = ImportSceneDesc.Draws[CurrentDrawIndex];

	if (!FRdcExportReader::ReadMeshJson(
		Draw.MeshJsonPath,
		Draw.EventId,
		CurrentMeshDesc
	))
	{
		FailCurrentDraw(TEXT("mesh json read failed"));
		return false;
	}

	// mesh json 自身不重复写 platform，沿用 scene.json 的平台信息。
	CurrentMeshDesc.Platform = ImportSceneDesc.Platform;
	if (!FRdcExportReader::ReadMeshBin(CurrentMeshDesc, CurrentMeshData))
	{
		FailCurrentDraw(TEXT("mesh binary read failed"));
		return false;
	}

	if (CurrentMeshDesc.VertexCount <= 0)
	{
		FailCurrentDraw(TEXT("mesh has no vertices"));
		return false;
	}

	if (Draw.MaterialJsonPath.IsEmpty() ||
		!FPaths::FileExists(Draw.MaterialJsonPath))
	{
		DisableCurrentMaterial(TEXT("material is unavailable"));
		return true;
	}

	if (!FRdcExportReader::ReadMaterialJson(
		Draw.MaterialJsonPath,
		Draw.EventId,
		CurrentMaterialDesc
	))
	{
		DisableCurrentMaterial(TEXT("material json read failed"));
		return true;
	}

	FString Error;
	if (!MaterialBuilder.IsValid() ||
		!MaterialBuilder->ValidateMaterialDesc(CurrentMaterialDesc, Error))
	{
		DisableCurrentMaterial(Error.IsEmpty()
			? TEXT("material validation failed")
			: Error);
		return true;
	}

	CurrentMaterialDesc.bConnectGraph =
		IsRdcMaterialGraphConnectable(CurrentMaterialDesc.Layout);

	if (!CurrentMaterialDesc.bConnectGraph)
	{
		const FString Reason = FString::Printf(
			TEXT("varying scalars %d > %d"),
			CountRdcVaryingScalars(CurrentMaterialDesc.Layout),
			RDC_MAX_PACKED_VARYING_SCALARS
		);
		ImportLog(FString::Printf(
			TEXT("[RDC2UE] Creating unwired material. eid=%d reason=%s"),
			Draw.EventId,
			*Reason
		));
	}
	else if (!RdcSceneImportPrivate::HasAllRequiredInputs(
		CurrentMaterialDesc,
		Error
	))
	{
		DisableCurrentMaterial(Error.IsEmpty()
			? TEXT("material input validation failed")
			: Error);
		return true;
	}

	bCurrentMaterialEnabled = true;
	ImportStage = CurrentMaterialDesc.Textures.Num() > 0
		? ESceneImportStage::ImportTexture
		: CurrentMaterialDesc.ConstantBuffers.Num() > 0
			? ESceneImportStage::ImportConstantBuffer
			: CurrentMaterialDesc.Buffers.Num() > 0
				? ESceneImportStage::ImportBufferData
				: ESceneImportStage::EnsureMasterMaterial;
	return true;
}

// ============================================================================
// 纹理与数据纹理导入
// ============================================================================

// 导入当前 draw 的一张普通纹理。
bool FRDC2UEImporterModule::ImportCurrentTexture()
{
	if (!CurrentMaterialDesc.Textures.IsValidIndex(CurrentTextureIndex))
	{
		AdvanceAfterTextures();
		return true;
	}

	const FRdcTextureSlotDesc& Desc =
		CurrentMaterialDesc.Textures[CurrentTextureIndex];
	const FRdcTextureImportOutcome Outcome = TextureImporter.IsValid()
		? TextureImporter->FindOrImportTexture(Desc)
		: FRdcTextureImportOutcome();

	if (!AcceptTexture(Desc.ParameterName, Outcome) &&
		CurrentMaterialDesc.bConnectGraph)
	{
		DisableCurrentMaterial(FString::Printf(
			TEXT("texture import failed: %s"),
			*Desc.ParameterName
		));
		return false;
	}

	++CurrentTextureIndex;
	if (CurrentTextureIndex >= CurrentMaterialDesc.Textures.Num())
	{
		AdvanceAfterTextures();
	}
	return true;
}

// 导入当前 draw 的一张 CBData 纹理。
bool FRDC2UEImporterModule::ImportCurrentConstantBuffer()
{
	const FRdcTextureImportOutcome Outcome = DataTextureImporter.IsValid()
		? DataTextureImporter->FindOrImportConstantBufferTexture(
			CurrentMaterialDesc.ConstantBuffers,
			CurrentMaterialDesc.Layout.DataTextureWidth,
			CurrentMaterialDesc.EventId
		)
		: FRdcTextureImportOutcome();

	if (!AcceptTexture(TEXT("CBData"), Outcome) &&
		CurrentMaterialDesc.bConnectGraph)
	{
		DisableCurrentMaterial(TEXT("CBData import failed"));
		return false;
	}

	AdvanceAfterConstantBuffer();
	return true;
}

// 导入当前 draw 的 Buffer DataTexture。
bool FRDC2UEImporterModule::ImportCurrentBufferData()
{
	if (!CurrentMaterialDesc.Buffers.IsValidIndex(CurrentBufferIndex))
	{
		AdvanceAfterBufferData();
		return true;
	}

	const FRdcBufferDataDesc& Desc = CurrentMaterialDesc.Buffers[CurrentBufferIndex];
	const FRdcTextureImportOutcome Outcome = DataTextureImporter.IsValid()
		? DataTextureImporter->FindOrImportDataTexture(
			Desc.ParameterName,
			Desc.AbsDataPath,
			CurrentMaterialDesc.Layout.DataTextureWidth
		)
		: FRdcTextureImportOutcome();

	if (!AcceptTexture(Desc.ParameterName, Outcome) &&
		CurrentMaterialDesc.bConnectGraph)
	{
		DisableCurrentMaterial(FString::Printf(
			TEXT("buffer data import failed: %s"),
			*Desc.ParameterName
		));
		return false;
	}

	++CurrentBufferIndex;
	if (CurrentBufferIndex >= CurrentMaterialDesc.Buffers.Num())
	{
		AdvanceAfterBufferData();
	}
	return true;
}

// ============================================================================
// 资源导入阶段推进
// ============================================================================

// 在纹理导入完成后切换状态。
void FRDC2UEImporterModule::AdvanceAfterTextures()
{
	ImportStage = CurrentMaterialDesc.ConstantBuffers.Num() > 0
		? ESceneImportStage::ImportConstantBuffer
		: CurrentMaterialDesc.Buffers.Num() > 0
			? ESceneImportStage::ImportBufferData
			: ESceneImportStage::EnsureMasterMaterial;
}

// 在常量缓冲导入完成后切换状态。
void FRDC2UEImporterModule::AdvanceAfterConstantBuffer()
{
	ImportStage = CurrentMaterialDesc.Buffers.Num() > 0
		? ESceneImportStage::ImportBufferData
		: ESceneImportStage::EnsureMasterMaterial;
}

// 在 Buffer 数据导入完成后切换状态。
void FRDC2UEImporterModule::AdvanceAfterBufferData()
{
	ImportStage = ESceneImportStage::EnsureMasterMaterial;
}


// 记录成功导入的纹理资源。
bool FRDC2UEImporterModule::AcceptTexture(
	const FString& ParameterName,
	const FRdcTextureImportOutcome& Outcome
)
{
	if (Outcome.Result == ERdcTextureImportResult::Failed ||
		Outcome.Texture == nullptr)
	{
		return false;
	}

	CurrentDrawTextures.Add(ParameterName, Outcome.Texture);
	return true;
}

// ============================================================================
// 材质、实例与场景 Actor 构建
// ============================================================================

// 确保当前 draw 的 Master Material 可用。
bool FRDC2UEImporterModule::EnsureCurrentMasterMaterial()
{
	const FRdcMasterMaterialOutcome Outcome = MaterialBuilder.IsValid()
		? MaterialBuilder->FindOrCreateMasterMaterial(
			CurrentMaterialDesc,
			CurrentDrawTextures
		)
		: FRdcMasterMaterialOutcome();

	if (Outcome.Result == ERdcMaterialAssetResult::Failed ||
		Outcome.Material == nullptr)
	{
		DisableCurrentMaterial(Outcome.Error.IsEmpty()
			? TEXT("master material creation failed")
			: Outcome.Error);
		return false;
	}

	CurrentMasterMaterial = Outcome.Material;
	// 不等待 shader 编译完成，材质编译交给 UE 后台处理。
	// 这样导入流程可以继续创建 MI / Mesh / Actor，避免被全局 shader 队列阻塞。
	ImportStage = ESceneImportStage::EnsureMaterialInstance;
	return true;
}

// 确保当前 draw 的 Material Instance 可用。
bool FRDC2UEImporterModule::EnsureCurrentMaterialInstance()
{
	const FRdcMaterialInstanceOutcome Outcome =
		MaterialBuilder.IsValid() && CurrentMasterMaterial.IsValid()
		? MaterialBuilder->FindOrCreateMaterialInstance(
			CurrentMaterialDesc,
			CurrentMasterMaterial.Get(),
			CurrentDrawTextures
		)
		: FRdcMaterialInstanceOutcome();

	if (Outcome.Result == ERdcMaterialAssetResult::Failed ||
		Outcome.Material == nullptr)
	{
		DisableCurrentMaterial(Outcome.Error.IsEmpty()
			? TEXT("Material Instance creation failed")
			: Outcome.Error);
		return false;
	}

	CurrentMaterialInstance = Outcome.Material;
	ImportStage = ESceneImportStage::BuildInstance;
	return true;
}

// 禁用当前 draw 的材质连接。
void FRDC2UEImporterModule::DisableCurrentMaterial(const FString& Reason)
{
	ImportLog(FString::Printf(
		TEXT("[RDC2UE] Material disabled. eid=%d reason=%s"),
		CurrentMeshDesc.EventId,
		*Reason
	), ELogVerbosity::Warning);

	bCurrentMaterialEnabled = false;
	CurrentDrawTextures.Reset();
	CurrentMasterMaterial.Reset();
	CurrentMaterialInstance.Reset();
	ImportStage = ESceneImportStage::BuildInstance;
}

// 构建并放置当前 draw 的场景实例。
bool FRDC2UEImporterModule::BuildCurrentInstance(UWorld* World)
{
	const FRdcShaderLayoutDesc* Layout =
		bCurrentMaterialEnabled &&
		CurrentMaterialInstance.IsValid() &&
		CurrentMaterialDesc.bConnectGraph
		? &CurrentMaterialDesc.Layout
		: nullptr;

	// 同一 draw 的所有 instances 合并为一个 mesh / 一个 actor。
	FRdcStaticMeshBuildData BuildData;
	bool bBuilt = FRdcStaticMeshBuilder::BuildMeshData(
		CurrentMeshDesc,
		CurrentMeshData,
		Layout,
		BuildData
	);

	if (!bBuilt && Layout != nullptr)
	{
		DisableCurrentMaterial(TEXT("packed varying mesh build failed"));
		bBuilt = FRdcStaticMeshBuilder::BuildMeshData(
			CurrentMeshDesc,
			CurrentMeshData,
			nullptr,
			BuildData
		);
	}

	bool bSucceeded = bBuilt;
	if (bSucceeded)
	{
		UStaticMesh* StaticMesh = FRdcStaticMeshBuilder::CreateStaticMeshAsset(
			BuildData,
			MeshAssetRootPath,
			CurrentMaterialInstance.Get()
		);
		bSucceeded = StaticMesh != nullptr &&
			FRdcLevelSpawner::SpawnStaticMeshActor(
				World,
				StaticMesh,
				BuildData,
				OutlinerRootFolder
			) != nullptr;
	}

	if (bSucceeded)
	{
		++ImportedInstances;
	}
	else
	{
		++FailedInstances;
		ImportLog(FString::Printf(
			TEXT("[RDC2UE] Mesh build/spawn failed. eid=%d"),
			CurrentMeshDesc.EventId
		), ELogVerbosity::Warning);
	}

	bCurrentDrawSucceeded = bSucceeded;
	CompleteCurrentDraw();
	return bSucceeded;
}


// ============================================================================
// draw 完成、失败与总统计
// ============================================================================

// 完成当前 draw 并更新统计。
void FRDC2UEImporterModule::CompleteCurrentDraw()
{
	if (bCurrentDrawSucceeded)
	{
		++SucceededDraws;
		ImportLog(FString::Printf(
			TEXT("[RDC2UE] Imported eid %d"),
			CurrentMeshDesc.EventId
		));
		if (bCurrentMaterialEnabled && CurrentMaterialInstance.IsValid())
		{
			++MaterializedDraws;
			if (CurrentMaterialDesc.bConnectGraph)
			{
				++WiredMaterialDraws;
			}
			else
			{
				++UnwiredMaterialDraws;
			}
		}
		else
		{
			++MateriallessDraws;
		}
	}
	else
	{
		++FailedDraws;
	}

	++CurrentDrawIndex;
	ResetCurrentDraw();
	ImportStage = ESceneImportStage::LoadDraw;
}

// 标记当前 draw 导入失败。
void FRDC2UEImporterModule::FailCurrentDraw(const FString& Reason)
{
	const int32 EventId = ImportSceneDesc.Draws.IsValidIndex(CurrentDrawIndex)
		? ImportSceneDesc.Draws[CurrentDrawIndex].EventId
		: 0;
	ImportLog(FString::Printf(
		TEXT("[RDC2UE] Draw failed. eid=%d reason=%s"),
		EventId,
		*Reason
	), ELogVerbosity::Warning);
	++FailedDraws;
	++CurrentDrawIndex;
	ResetCurrentDraw();
	ImportStage = ESceneImportStage::LoadDraw;
}

// 完成整次场景导入并写出统计。
bool FRDC2UEImporterModule::FinishSceneImport()
{
	ImportLog(FString::Printf(
		TEXT("[RDC2UE] Import finished. draws=%d/%d materials=%d/%d wired=%d unwired=%d instances=%d/%d"),
		SucceededDraws,
		FailedDraws,
		MaterializedDraws,
		MateriallessDraws,
		WiredMaterialDraws,
		UnwiredMaterialDraws,
		ImportedInstances,
		FailedInstances
	));
	WriteImportLogFile();

	if (GEditor != nullptr)
	{
		GEditor->RedrawAllViewports(false);
	}

	ImportTickerHandle.Reset();
	ImportSceneDesc = FRdcSceneDesc();
	ResetCurrentDraw();
	CurrentDrawIndex = 0;
	ImportStage = ESceneImportStage::LoadDraw;
	return false;
}


// ============================================================================
// 临时状态与统计重置
// ============================================================================

// 清理当前 draw 的临时状态。
void FRDC2UEImporterModule::ResetCurrentDraw()
{
	CurrentMaterialDesc = FRdcMaterialDesc();
	CurrentMeshDesc = FRdcMeshDesc();
	CurrentMeshData = FRdcMeshData();
	CurrentDrawTextures.Reset();
	CurrentMasterMaterial.Reset();
	CurrentMaterialInstance.Reset();
	bCurrentMaterialEnabled = false;
	CurrentTextureIndex = 0;
	CurrentBufferIndex = 0;
	bCurrentDrawSucceeded = false;
}

// 重置本次导入统计数据。
void FRDC2UEImporterModule::ResetStatistics()
{
	SucceededDraws = 0;
	FailedDraws = 0;
	MaterializedDraws = 0;
	MateriallessDraws = 0;
	WiredMaterialDraws = 0;
	UnwiredMaterialDraws = 0;
	ImportedInstances = 0;
	FailedInstances = 0;
}

IMPLEMENT_MODULE(FRDC2UEImporterModule, RDC2UEImporter)

#undef LOCTEXT_NAMESPACE
