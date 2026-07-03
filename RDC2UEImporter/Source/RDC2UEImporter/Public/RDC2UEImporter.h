// 场景导入模块声明：维护分阶段导入状态和统计信息。
// Copyright Epic Games, Inc. All Rights Reserved.

#pragma once

#include "CoreMinimal.h"
#include "Modules/ModuleManager.h"
#include "RdcTypes.h"

// ============================================================================
// 前置声明
// ============================================================================

class FExtender;
class FMenuBuilder;
class FRdcDataTextureImporter;
class FRdcMaterialBuilder;
class FRdcTextureImporter;
class UMaterial;
class UMaterialInstanceConstant;
class UTexture2D;
class UWorld;
struct FRdcTextureImportOutcome;

// ============================================================================
// 导入模块状态与入口
// ============================================================================

class FRDC2UEImporterModule : public IModuleInterface
{
public:
	// 注册插件模块和菜单入口。
	virtual void StartupModule() override;
	// 清理插件模块和菜单入口。
	virtual void ShutdownModule() override;

private:
	enum class ESceneImportStage : uint8
	{
		LoadDraw,
		ImportTexture,
		ImportConstantBuffer,
		ImportBufferData,
		EnsureMasterMaterial,
		EnsureMaterialInstance,
		BuildInstance
	};

	// 单步推进结果：Continue 表示本帧可继续推进，Yield 表示需让出本帧。
	enum class EImportStep : uint8
	{
		Continue,
		Yield
	};

	// 添加 RDC2UE 导入菜单项。
	void AddMenuExtension(FMenuBuilder& MenuBuilder);
	// 响应导入菜单点击事件。
	void OnImportSceneClicked();
	// 打开 scene.json 文件选择窗口。
	bool OpenSceneFileDialog(FString& OutScenePath);

	// 初始化场景导入任务。
	void StartSceneImport(const FRdcSceneDesc& SceneDesc);
	// 停止当前场景导入任务。
	void StopSceneImport();
	// 按 Tick 推进分批导入。
	bool TickSceneImport(float DeltaTime);
	// 在一帧的时间预算内连续推进；返回 Yield 时让出本帧。
	EImportStep StepSceneImport();

	// 读取当前 draw 的 mesh 和材质描述。
	bool LoadCurrentDraw();
	// 导入当前 draw 的一张普通纹理。
	bool ImportCurrentTexture();
	// 导入当前 draw 的一张 CBData 纹理。
	bool ImportCurrentConstantBuffer();
	// 导入当前 draw 的 Buffer DataTexture。
	bool ImportCurrentBufferData();
	// 确保当前 draw 的 Master Material 可用。
	bool EnsureCurrentMasterMaterial();
	// 确保当前 draw 的 Material Instance 可用。
	bool EnsureCurrentMaterialInstance();
	// 构建并放置当前 draw 的场景实例。
	bool BuildCurrentInstance(UWorld* World);

	// 在纹理导入完成后切换状态。
	void AdvanceAfterTextures();
	// 在常量缓冲导入完成后切换状态。
	void AdvanceAfterConstantBuffer();
	// 在 Buffer 数据导入完成后切换状态。
	void AdvanceAfterBufferData();
	// 记录成功导入的纹理资源。
	bool AcceptTexture(
		const FString& ParameterName,
		const FRdcTextureImportOutcome& Outcome
	);
	// 禁用当前 draw 的材质连接。
	void DisableCurrentMaterial(const FString& Reason);

	// 完成当前 draw 并更新统计。
	void CompleteCurrentDraw();
	// 标记当前 draw 导入失败。
	void FailCurrentDraw(const FString& Reason);
	// 完成整次场景导入并写出统计。
	bool FinishSceneImport();
	// 清理当前 draw 的临时状态。
	void ResetCurrentDraw();
	// 重置本次导入统计数据。
	void ResetStatistics();
	// 重置导入日志缓存。
	void ResetImportLog(const FString& SceneDir);
	// 把导入日志写入导出目录。
	void WriteImportLogFile() const;
	void ImportLog(const FString& Message, ELogVerbosity::Type Verbosity = ELogVerbosity::Log);

private:
	TSharedPtr<FExtender> MenuExtender;
	TSharedPtr<FRdcTextureImporter> TextureImporter;
	TSharedPtr<FRdcDataTextureImporter> DataTextureImporter;
	TSharedPtr<FRdcMaterialBuilder> MaterialBuilder;

	FRdcSceneDesc ImportSceneDesc;
	FRdcMaterialDesc CurrentMaterialDesc;
	FRdcMeshDesc CurrentMeshDesc;
	FRdcMeshData CurrentMeshData;
	TMap<FString, TWeakObjectPtr<UTexture2D>> CurrentDrawTextures;
	TWeakObjectPtr<UMaterial> CurrentMasterMaterial;
	TWeakObjectPtr<UMaterialInstanceConstant> CurrentMaterialInstance;
	ESceneImportStage ImportStage = ESceneImportStage::LoadDraw;

	bool bCurrentMaterialEnabled = false;
	int32 CurrentDrawIndex = 0;
	int32 CurrentTextureIndex = 0;
	int32 CurrentBufferIndex = 0;
	bool bCurrentDrawSucceeded = false;

	int32 SucceededDraws = 0;
	int32 FailedDraws = 0;
	int32 MaterializedDraws = 0;
	int32 MateriallessDraws = 0;
	int32 WiredMaterialDraws = 0;
	int32 UnwiredMaterialDraws = 0;
	int32 ImportedInstances = 0;
	int32 FailedInstances = 0;

	FString MeshAssetRootPath;
	FString TextureAssetRootPath;
	FString DataTextureAssetRootPath;
	FString MasterMaterialAssetRootPath;
	FString MaterialInstanceAssetRootPath;
	FString OutlinerRootFolder;
	FString ImportLogPath;
	TArray<FString> ImportLogLines;

	float ImportTickInterval = 0.0f;
	// 每帧给导入流程的时间预算（秒）；用满即让出，保证编辑器可响应。
	static constexpr double FrameTimeBudgetSeconds = 0.010;
	FDelegateHandle ImportTickerHandle;
};
