// 导入普通纹理并还原 sRGB、寻址和过滤设置。
#include "RdcTextureImporter.h"

#include "RdcAssetUtils.h"

#include "AssetRegistryModule.h"
#include "Engine/Texture2D.h"
#include "Factories/TextureFactory.h"
#include "Misc/Paths.h"
#include "UObject/Package.h"

DEFINE_LOG_CATEGORY_STATIC(LogRdcTextureImporter, Fatal, All);


// ============================================================================
// 私有命名工具
// ============================================================================

namespace RdcTextureImporterPrivate
{
	// 规范化枚举文本。
	static FString NormalizeEnumText(FString Value)
	{
		Value.TrimStartAndEndInline();
		Value.ToLowerInline();
		return Value;
	}

	// 规范化路径片段名称。
	static FString SanitizePathSegment(FString Value)
	{
		return RdcAssetUtils::SanitizeName(MoveTemp(Value), TEXT("Default"));
	}

	// Address 解析
	// 解析纹理寻址模式。
	static TextureAddress ParseAddressMode(const FString& AddressText)
	{
		const FString Value = NormalizeEnumText(AddressText);
		if (Value.Contains(TEXT("mirror")))
		{
			return TA_Mirror;
		}
		if (Value.Contains(TEXT("clamp")) || Value.Contains(TEXT("border")))
		{
			return TA_Clamp;
		}
		return TA_Wrap;
	}

	// 生成寻址模式短码。
	static TCHAR AddressCode(const FString& AddressText)
	{
		switch (ParseAddressMode(AddressText))
		{
		case TA_Clamp: return TEXT('C');
		case TA_Mirror: return TEXT('M');
		default: return TEXT('W');
		}
	}

	// Filter 解析
	// 解析纹理过滤模式。
	static TextureFilter ParseFilterMode(const FRdcSamplerDesc& Sampler)
	{
		FString MinFilter;
		FString MagFilter;
		FString MipFilter;

		if (Sampler.Filter.IsValidIndex(0))
		{
			MinFilter = NormalizeEnumText(Sampler.Filter[0]);
		}
		if (Sampler.Filter.IsValidIndex(1))
		{
			MagFilter = NormalizeEnumText(Sampler.Filter[1]);
		}
		if (Sampler.Filter.IsValidIndex(2))
		{
			MipFilter = NormalizeEnumText(Sampler.Filter[2]);
		}

		if (MinFilter.Contains(TEXT("point")) &&
			MagFilter.Contains(TEXT("point")) &&
			!MipFilter.Contains(TEXT("linear")))
		{
			return TF_Nearest;
		}
		if (MipFilter.Contains(TEXT("linear")) || Sampler.Anisotropy > 1.0f)
		{
			return TF_Trilinear;
		}
		return TF_Bilinear;
	}

	// 生成过滤模式短码。
	static TCHAR FilterCode(const FRdcSamplerDesc& Sampler)
	{
		switch (ParseFilterMode(Sampler))
		{
		case TF_Nearest: return TEXT('P');
		case TF_Trilinear: return TEXT('T');
		default: return TEXT('B');
		}
	}
}


// ============================================================================
// 构造与公开导入入口
// ============================================================================

// 初始化普通纹理导入器。
FRdcTextureImporter::FRdcTextureImporter(const FString& InTextureAssetRootPath)
	: TextureAssetRootPath(InTextureAssetRootPath)
{
	TextureAssetRootPath.RemoveFromEnd(TEXT("/"));
}

// 导入或复用纹理
// 查找或导入普通纹理资产。
FRdcTextureImportOutcome FRdcTextureImporter::FindOrImportTexture(
	const FRdcTextureSlotDesc& TextureDesc
)
{
	FRdcTextureImportOutcome Outcome;

	// 检查源文件
	FRdcTextureSlotDesc NormalizedDesc = TextureDesc;
	FPaths::NormalizeFilename(NormalizedDesc.AbsTexturePath);

	if (NormalizedDesc.AbsTexturePath.IsEmpty() ||
		!FPaths::FileExists(NormalizedDesc.AbsTexturePath))
	{
		UE_LOG(
			LogRdcTextureImporter,
			Warning,
			TEXT("[RDC2UE][Texture] Source does not exist: %s"),
			*NormalizedDesc.AbsTexturePath
		);
		return Outcome;
	}

	// 复用
	const FString TextureKey = BuildTextureKey(NormalizedDesc);
	if (const TWeakObjectPtr<UTexture2D>* Cached = TextureCache.Find(TextureKey))
	{
		if (Cached->IsValid())
		{
			Outcome.Texture = Cached->Get();
			Outcome.Result = ERdcTextureImportResult::Reused;
			Outcome.AssetPath = Outcome.Texture->GetPathName();
			return Outcome;
		}
	}

	// 导入
	const FString AssetName = MakeTextureAssetName(NormalizedDesc);
	UTexture2D* Texture = LoadExistingTexture(AssetName);
	const bool bExisting = Texture != nullptr;
	if (Texture == nullptr)
	{
		Texture = ImportTexture(NormalizedDesc, AssetName);
	}
	if (Texture == nullptr)
	{
		return Outcome;
	}

	ApplyTextureSettings(Texture, NormalizedDesc);
	TextureCache.Add(TextureKey, Texture);

	Outcome.Texture = Texture;
	Outcome.Result = bExisting
		? ERdcTextureImportResult::Reused
		: ERdcTextureImportResult::Imported;
	Outcome.AssetPath = Texture->GetPathName();
	return Outcome;
}


// ============================================================================
// 缓存、变体与资产路径
// ============================================================================

// 清空导入缓存。
void FRdcTextureImporter::ResetCache()
{
	TextureCache.Reset();
}

// 采样变体 = sRGB + 是否数据纹理 + 采样器设置
// 生成纹理导入变体描述。
FString FRdcTextureImporter::BuildTextureVariant(
	const FRdcTextureSlotDesc& TextureDesc
) const
{
	using namespace RdcTextureImporterPrivate;

	FString Variant = TextureDesc.bSRGB ? TEXT("SRGB") : TEXT("Lin");
	if (TextureDesc.bIsDataTexture)
	{
		Variant += TEXT("_Data");
	}
	if (TextureDesc.bNoMipmaps)
	{
		Variant += TEXT("_NoMips");
	}

	if (TextureDesc.bHasSampler)
	{
		const TCHAR U = TextureDesc.Sampler.Address.IsValidIndex(0)
			? AddressCode(TextureDesc.Sampler.Address[0])
			: TEXT('W');
		const TCHAR V = TextureDesc.Sampler.Address.IsValidIndex(1)
			? AddressCode(TextureDesc.Sampler.Address[1])
			: TEXT('W');
		Variant += FString::Printf(
			TEXT("_%c%c%c"),
			U,
			V,
			FilterCode(TextureDesc.Sampler)
		);
	}

	return SanitizePathSegment(Variant);
}

// 去重键 = 源路径 + 采样
// 生成纹理缓存键。
FString FRdcTextureImporter::BuildTextureKey(
	const FRdcTextureSlotDesc& TextureDesc
) const
{
	FString SourcePath = TextureDesc.AbsTexturePath;
	FPaths::NormalizeFilename(SourcePath);
	SourcePath.ToLowerInline();
	return SourcePath + TEXT("|") + BuildTextureVariant(TextureDesc);
}

// 采样变体作为资产名后缀，不同采样设置生成不同资产
// T_xxx_rdc.png -> T_xxx_SRGB_WWT
// 生成纹理资产名。
FString FRdcTextureImporter::MakeTextureAssetName(
	const FRdcTextureSlotDesc& TextureDesc
) const
{
	FString BaseName = FPaths::GetBaseFilename(TextureDesc.AbsTexturePath);
	BaseName.RemoveFromEnd(TEXT("_rdc"), ESearchCase::IgnoreCase);
	BaseName = RdcTextureImporterPrivate::SanitizePathSegment(BaseName);
	return BaseName + TEXT("_") + BuildTextureVariant(TextureDesc);
}

// 生成纹理 Package 路径。
FString FRdcTextureImporter::MakeTexturePackageName(
	const FString& TextureAssetName
) const
{
	return FString::Printf(
		TEXT("%s/%s"),
		*TextureAssetRootPath,
		*TextureAssetName
	);
}

// 生成纹理对象路径。
FString FRdcTextureImporter::MakeTextureObjectPath(
	const FString& TextureAssetName
) const
{
	const FString PackageName = MakeTexturePackageName(TextureAssetName);
	return FString::Printf(TEXT("%s.%s"), *PackageName, *TextureAssetName);
}

// ============================================================================
// UE 纹理资产加载与导入
// ============================================================================

// 加载已存在的纹理资产。
UTexture2D* FRdcTextureImporter::LoadExistingTexture(
	const FString& TextureAssetName
) const
{
	return LoadObject<UTexture2D>(
		nullptr,
		*MakeTextureObjectPath(TextureAssetName),
		nullptr,
		LOAD_NoWarn
	);
}

// 导入新纹理
// 把源图片导入为 UE 纹理。
UTexture2D* FRdcTextureImporter::ImportTexture(
	const FRdcTextureSlotDesc& TextureDesc,
	const FString& TextureAssetName
) const
{
	const FString PackageName = MakeTexturePackageName(TextureAssetName);
	UPackage* Package = CreatePackage(nullptr, *PackageName);
	if (Package == nullptr)
	{
		return nullptr;
	}
	Package->FullyLoad();

	UTextureFactory* Factory = NewObject<UTextureFactory>();
	if (Factory == nullptr)
	{
		return nullptr;
	}

	bool bCanceled = false;
	UTexture2D* Texture = Cast<UTexture2D>(Factory->FactoryCreateFile(
		UTexture2D::StaticClass(),
		Package,
		FName(*TextureAssetName),
		RF_Public | RF_Standalone,
		TextureDesc.AbsTexturePath,
		nullptr,
		GWarn,
		bCanceled
	));
	if (bCanceled || Texture == nullptr)
	{
		return nullptr;
	}

	FAssetRegistryModule::AssetCreated(Texture);
	Package->MarkPackageDirty();
	return Texture;
}

// ============================================================================
// 纹理采样设置
// ============================================================================

// 应用纹理设置
// 应用纹理采样和 sRGB 设置。
bool FRdcTextureImporter::ApplyTextureSettings(
	UTexture2D* Texture,
	const FRdcTextureSlotDesc& TextureDesc
) const
{
	using namespace RdcTextureImporterPrivate;

	if (Texture == nullptr)
	{
		return false;
	}

	const TextureAddress AddressX = TextureDesc.bHasSampler &&
		TextureDesc.Sampler.Address.IsValidIndex(0)
		? ParseAddressMode(TextureDesc.Sampler.Address[0])
		: TA_Wrap;
	const TextureAddress AddressY = TextureDesc.bHasSampler &&
		TextureDesc.Sampler.Address.IsValidIndex(1)
		? ParseAddressMode(TextureDesc.Sampler.Address[1])
		: TA_Wrap;
	const TextureFilter Filter = TextureDesc.bIsDataTexture
		? TF_Nearest
		: TextureDesc.bHasSampler
			? ParseFilterMode(TextureDesc.Sampler)
			: TF_Default;

	// 数据纹理和 mobile atlas 都不让 UE 自动生成 mip。
	const bool bForceNoMipmaps = TextureDesc.bIsDataTexture || TextureDesc.bNoMipmaps;
	const bool bNeverStream = bForceNoMipmaps;
	const bool bEffectiveSRGB = TextureDesc.bIsDataTexture ? false : TextureDesc.bSRGB;
	const TextureMipGenSettings MipSettings = bForceNoMipmaps
		? TMGS_NoMipmaps
		: TMGS_FromTextureGroup;
	const TextureCompressionSettings Compression = TextureDesc.bIsDataTexture
		? TC_VectorDisplacementmap
		: TC_Default;

	const bool bChanged =
		Texture->SRGB != bEffectiveSRGB ||
		Texture->CompressionSettings != Compression ||
		Texture->LODGroup != TEXTUREGROUP_World ||
		Texture->AddressX != AddressX ||
		Texture->AddressY != AddressY ||
		Texture->Filter != Filter ||
		Texture->MipGenSettings != MipSettings ||
		Texture->NeverStream != bNeverStream;

	if (!bChanged)
	{
		return false;
	}

	Texture->Modify();
	Texture->SRGB = bEffectiveSRGB;
	Texture->CompressionSettings = Compression;
	Texture->LODGroup = TEXTUREGROUP_World;
	Texture->AddressX = AddressX;
	Texture->AddressY = AddressY;
	Texture->Filter = Filter;
	Texture->MipGenSettings = MipSettings;
	Texture->NeverStream = bNeverStream;
	Texture->PostEditChange();
	Texture->MarkPackageDirty();
	return true;
}
