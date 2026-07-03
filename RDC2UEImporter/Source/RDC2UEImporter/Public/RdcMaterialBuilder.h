#pragma once

// Master Material 与 Material Instance 构建接口。

#include "CoreMinimal.h"
#include "RdcTypes.h"

class UMaterial;
class UMaterialInstanceConstant;
class UTexture2D;

enum class ERdcMaterialAssetResult : uint8
{
	Created,
	Reused,
	Failed
};

// ============================================================================
// 材质构建结果
// ============================================================================

struct FRdcMasterMaterialOutcome
{
	UMaterial* Material = nullptr;
	ERdcMaterialAssetResult Result = ERdcMaterialAssetResult::Failed;
	FString AssetPath;
	FString Error;
};

struct FRdcMaterialInstanceOutcome
{
	UMaterialInstanceConstant* Material = nullptr;
	ERdcMaterialAssetResult Result = ERdcMaterialAssetResult::Failed;
	FString AssetPath;
	FString Error;
};

// ============================================================================
// 材质构建器声明
// ============================================================================

class FRdcMaterialBuilder
{
public:
	// 初始化材质构建器路径和缓存。
	FRdcMaterialBuilder(
		const FString& InMasterAssetRootPath,
		const FString& InInstanceAssetRootPath
	);

	// 检查材质描述是否可用于构建。
	bool ValidateMaterialDesc(
		const FRdcMaterialDesc& MaterialDesc,
		FString& OutError
	) const;

	// 查找或创建 Master Material。
	FRdcMasterMaterialOutcome FindOrCreateMasterMaterial(
		const FRdcMaterialDesc& MaterialDesc,
		const TMap<FString, TWeakObjectPtr<UTexture2D>>& InputTextures
	);

	// 查找或创建 Material Instance。
	FRdcMaterialInstanceOutcome FindOrCreateMaterialInstance(
		const FRdcMaterialDesc& MaterialDesc,
		UMaterial* ParentMaterial,
		const TMap<FString, TWeakObjectPtr<UTexture2D>>& InputTextures
	);

	// 清空导入缓存。
	void ResetCache();

private:
	// 生成 Master Material 的 shader 缓存键。
	FString BuildShaderKey(const FRdcMaterialDesc& MaterialDesc) const;
	// 生成 Master Material 资产名。
	FString MakeMasterMaterialName(const FRdcMaterialDesc& MaterialDesc) const;
	// 生成 Material Instance 资产名。
	FString MakeMaterialInstanceName(int32 EventId) const;

	// 加载已有 Master Material。
	UMaterial* LoadExistingMaster(const FString& MaterialName) const;
	// 加载已有 Material Instance。
	UMaterialInstanceConstant* LoadExistingInstance(
		const FString& InstanceName
	) const;

	// 创建 Master Material 和节点图。
	UMaterial* CreateMasterMaterial(
		const FRdcMaterialDesc& MaterialDesc,
		const TMap<FString, TWeakObjectPtr<UTexture2D>>& InputTextures,
		const FString& MaterialName,
		FString& OutError
	) const;

	// 创建或更新 Material Instance 参数。
	UMaterialInstanceConstant* CreateOrUpdateMaterialInstance(
		const FRdcMaterialDesc& MaterialDesc,
		UMaterial* ParentMaterial,
		const TMap<FString, TWeakObjectPtr<UTexture2D>>& InputTextures,
		const FString& InstanceName,
		bool& bOutNewAsset,
		FString& OutError
	) const;

private:
	FString MasterAssetRootPath;
	FString InstanceAssetRootPath;
	TMap<FString, TWeakObjectPtr<UMaterial>> MasterCache;
	TMap<int32, TWeakObjectPtr<UMaterialInstanceConstant>> InstanceCache;
};
