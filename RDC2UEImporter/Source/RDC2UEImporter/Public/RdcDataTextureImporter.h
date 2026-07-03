#pragma once

// 原始字节数据纹理导入接口。

#include "CoreMinimal.h"
#include "RdcTextureImporter.h"
#include "RdcTypes.h"

class UTexture2D;

// ============================================================================
// 数据纹理导入器声明
// ============================================================================

class FRdcDataTextureImporter
{
public:
	// 初始化 FRdcDataTextureImporter。
	explicit FRdcDataTextureImporter(const FString& InAssetRootPath);

	// 查找或导入 CBData 数据纹理。
	FRdcTextureImportOutcome FindOrImportConstantBufferTexture(
		const TArray<FRdcConstantBufferDesc>& ConstantBuffers,
		int32 Width,
		int32 EventId
	);

	// 查找或导入 Buffer 数据纹理。
	FRdcTextureImportOutcome FindOrImportDataTexture(
		const FString& ParameterName,
		const FString& DataPath,
		int32 Width
	);

	// 清空导入缓存。
	void ResetCache();

private:
	// 查找或创建数据纹理资产。
	FRdcTextureImportOutcome FindOrCreateTexture(
		const FString& AssetName,
		const FString& CacheNamespace,
		const TArray<uint8>& RawRgbaBytes,
		int32 Width,
		int32 Height
	);

	// 根据源数据生成内容标识。
	FString BuildContentId(const TArray<uint8>& Data) const;
	// 生成资源缓存键。
	FString BuildCacheKey(
		const FString& CacheNamespace,
		const TArray<uint8>& Data,
		int32 Width
	) const;
	// 生成数据纹理资产名。
	FString MakeAssetName(
		const FString& ParameterName,
		const FString& DataPath
	) const;
	// 生成 UE Package 路径。
	FString MakePackageName(const FString& AssetName) const;
	// 生成 UE 对象路径。
	FString MakeObjectPath(const FString& AssetName) const;

	// 加载已存在的纹理资产。
	UTexture2D* LoadExistingTexture(const FString& AssetName) const;
	// 创建或更新数据纹理资产。
	UTexture2D* CreateOrUpdateTexture(
		const FString& AssetName,
		const TArray<uint8>& RawRgbaBytes,
		int32 Width,
		int32 Height,
		bool& bOutNewAsset
	) const;

private:
	FString AssetRootPath;
	TMap<FString, TWeakObjectPtr<UTexture2D>> TextureCache;
};
