#pragma once

// 普通纹理导入和采样设置接口。

#include "CoreMinimal.h"
#include "RdcTypes.h"

class UTexture2D;

enum class ERdcTextureImportResult : uint8
{
	Imported,
	Reused,
	Failed
};

// ============================================================================
// 普通纹理导入结果
// ============================================================================

struct FRdcTextureImportOutcome
{
	UTexture2D* Texture = nullptr;
	ERdcTextureImportResult Result = ERdcTextureImportResult::Failed;
	FString AssetPath;
};

// ============================================================================
// 普通纹理导入器声明
// ============================================================================

class FRdcTextureImporter
{
public:
	// 初始化普通纹理导入器。
	explicit FRdcTextureImporter(const FString& InTextureAssetRootPath);

	// 查找或导入普通纹理资产。
	FRdcTextureImportOutcome FindOrImportTexture(
		const FRdcTextureSlotDesc& TextureDesc
	);

	// 清空导入缓存。
	void ResetCache();

private:
	// 生成纹理导入变体描述。
	FString BuildTextureVariant(const FRdcTextureSlotDesc& TextureDesc) const;
	// 生成纹理缓存键。
	FString BuildTextureKey(const FRdcTextureSlotDesc& TextureDesc) const;
	// 生成纹理资产名。
	FString MakeTextureAssetName(const FRdcTextureSlotDesc& TextureDesc) const;
	// 生成纹理 Package 路径。
	FString MakeTexturePackageName(const FString& TextureAssetName) const;
	// 生成纹理对象路径。
	FString MakeTextureObjectPath(const FString& TextureAssetName) const;

	// 加载已存在的纹理资产。
	UTexture2D* LoadExistingTexture(const FString& TextureAssetName) const;
	// 把源图片导入为 UE 纹理。
	UTexture2D* ImportTexture(
		const FRdcTextureSlotDesc& TextureDesc,
		const FString& TextureAssetName
	) const;
	// 应用纹理采样和 sRGB 设置。
	bool ApplyTextureSettings(
		UTexture2D* Texture,
		const FRdcTextureSlotDesc& TextureDesc
	) const;

private:
	FString TextureAssetRootPath;
	TMap<FString, TWeakObjectPtr<UTexture2D>> TextureCache;
};
