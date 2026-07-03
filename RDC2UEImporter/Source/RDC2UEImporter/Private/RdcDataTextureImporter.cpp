// 将 CB/Buffer 原始字节组装并创建为无损数据纹理。
#include "RdcDataTextureImporter.h"

#include "RdcAssetUtils.h"

#include "AssetRegistryModule.h"
#include "Engine/Texture2D.h"
#include "Misc/FileHelper.h"
#include "Misc/SecureHash.h"
#include "UObject/Package.h"
#include "UObject/UObjectGlobals.h"

DEFINE_LOG_CATEGORY_STATIC(LogRdcDataTextureImporter, Fatal, All);


// ============================================================================
// 私有命名工具
// ============================================================================

namespace RdcDataTextureImporterPrivate
{
	// 规范化 UE 资产名称。
	static FString SanitizeAssetName(FString Value)
	{
		return RdcAssetUtils::SanitizeName(MoveTemp(Value), TEXT("DataTexture"));
	}

	// 计算数据纹理每行字节数。
	static bool GetRowByteCount(int32 Width, int64& OutRowByteCount)
	{
		OutRowByteCount = static_cast<int64>(Width) * 4;
		return Width > 0 && OutRowByteCount > 0 && OutRowByteCount <= MAX_int32;
	}

	using RdcAssetUtils::LoadOrCreatePackage;

	// 将 RGBA 原始数据转换为 BGRA。
	static void ConvertRgbaToBgra(
		const TArray<uint8>& RgbaBytes,
		TArray<uint8>& OutBgraBytes
	)
	{
		OutBgraBytes.SetNumUninitialized(RgbaBytes.Num());
		for (int32 Index = 0; Index < RgbaBytes.Num(); Index += 4)
		{
			OutBgraBytes[Index + 0] = RgbaBytes[Index + 2];
			OutBgraBytes[Index + 1] = RgbaBytes[Index + 1];
			OutBgraBytes[Index + 2] = RgbaBytes[Index + 0];
			OutBgraBytes[Index + 3] = RgbaBytes[Index + 3];
		}
	}
}


// ============================================================================
// 构造与公开导入入口
// ============================================================================

// 初始化 FRdcDataTextureImporter。
FRdcDataTextureImporter::FRdcDataTextureImporter(const FString& InAssetRootPath)
	: AssetRootPath(InAssetRootPath)
{
	AssetRootPath.RemoveFromEnd(TEXT("/"));
}

// 查找或导入 CBData 数据纹理。
FRdcTextureImportOutcome FRdcDataTextureImporter::FindOrImportConstantBufferTexture(
	const TArray<FRdcConstantBufferDesc>& ConstantBuffers,
	int32 Width,
	int32 EventId
)
{
	FRdcTextureImportOutcome Outcome;
	if (ConstantBuffers.Num() == 0)
	{
		return Outcome;
	}

	int64 RowByteCount = 0;
	if (!RdcDataTextureImporterPrivate::GetRowByteCount(Width, RowByteCount))
	{
		return Outcome;
	}

	TArray<FRdcConstantBufferDesc> SortedBuffers = ConstantBuffers;
	SortedBuffers.Sort([](
		const FRdcConstantBufferDesc& A,
		const FRdcConstantBufferDesc& B
	)
	{
		return A.Slot < B.Slot;
	});

	const int32 MaxSlot = SortedBuffers.Last().Slot;
	if (MaxSlot < 0)
	{
		return Outcome;
	}

	const int64 TotalByteCount = RowByteCount * (static_cast<int64>(MaxSlot) + 1);
	if (TotalByteCount <= 0 || TotalByteCount > MAX_int32)
	{
		return Outcome;
	}

	TArray<uint8> CombinedBytes;
	CombinedBytes.SetNumZeroed(static_cast<int32>(TotalByteCount));

	for (const FRdcConstantBufferDesc& Desc : SortedBuffers)
	{
		if (Desc.Slot < 0 || Desc.Slot > MaxSlot ||
			Desc.AbsDataPath.IsEmpty() || !FPaths::FileExists(Desc.AbsDataPath))
		{
			UE_LOG(
				LogRdcDataTextureImporter,
				Warning,
				TEXT("[RDC2UE][CB] Invalid source. slot=%d path=%s"),
				Desc.Slot,
				*Desc.AbsDataPath
			);
			return Outcome;
		}

		TArray<uint8> SourceBytes;
		if (!FFileHelper::LoadFileToArray(SourceBytes, *Desc.AbsDataPath) ||
			SourceBytes.Num() <= 0 || SourceBytes.Num() > RowByteCount)
		{
			UE_LOG(
				LogRdcDataTextureImporter,
				Warning,
				TEXT("[RDC2UE][CB] Failed to read source. slot=%d path=%s bytes=%d"),
				Desc.Slot,
				*Desc.AbsDataPath,
				SourceBytes.Num()
			);
			return Outcome;
		}

		const int64 DestinationOffset = static_cast<int64>(Desc.Slot) * RowByteCount;
		FMemory::Memcpy(
			CombinedBytes.GetData() + static_cast<int32>(DestinationOffset),
			SourceBytes.GetData(),
			SourceBytes.Num()
		);
	}

	return FindOrCreateTexture(
		FString::Printf(TEXT("CBData_eid_%d"), EventId),
		TEXT("CBData"),
		CombinedBytes,
		Width,
		MaxSlot + 1
	);
}

// 查找或导入 Buffer 数据纹理。
FRdcTextureImportOutcome FRdcDataTextureImporter::FindOrImportDataTexture(
	const FString& ParameterName,
	const FString& DataPath,
	int32 Width
)
{
	FRdcTextureImportOutcome Outcome;
	FString NormalizedPath = DataPath;
	FPaths::NormalizeFilename(NormalizedPath);

	int64 RowByteCount = 0;
	if (NormalizedPath.IsEmpty() || !FPaths::FileExists(NormalizedPath) ||
		!RdcDataTextureImporterPrivate::GetRowByteCount(Width, RowByteCount))
	{
		return Outcome;
	}

	TArray<uint8> RawBytes;
	if (!FFileHelper::LoadFileToArray(RawBytes, *NormalizedPath) ||
		RawBytes.Num() <= 0 || RawBytes.Num() % RowByteCount != 0)
	{
		UE_LOG(
			LogRdcDataTextureImporter,
			Warning,
			TEXT("[RDC2UE][DataTexture] Invalid source: %s"),
			*NormalizedPath
		);
		return Outcome;
	}

	const int64 Height64 = RawBytes.Num() / RowByteCount;
	if (Height64 <= 0 || Height64 > MAX_int32)
	{
		return Outcome;
	}

	return FindOrCreateTexture(
		MakeAssetName(ParameterName, NormalizedPath),
		ParameterName,
		RawBytes,
		Width,
		static_cast<int32>(Height64)
	);
}

// ============================================================================
// 数据纹理创建与复用
// ============================================================================

// 查找或创建数据纹理资产。
FRdcTextureImportOutcome FRdcDataTextureImporter::FindOrCreateTexture(
	const FString& AssetName,
	const FString& CacheNamespace,
	const TArray<uint8>& RawRgbaBytes,
	int32 Width,
	int32 Height
)
{
	FRdcTextureImportOutcome Outcome;
	const FString CacheKey = BuildCacheKey(
		CacheNamespace,
		RawRgbaBytes,
		Width
	);

	if (const TWeakObjectPtr<UTexture2D>* Cached = TextureCache.Find(CacheKey))
	{
		if (Cached->IsValid())
		{
			Outcome.Texture = Cached->Get();
			Outcome.Result = ERdcTextureImportResult::Reused;
			Outcome.AssetPath = Outcome.Texture->GetPathName();
			return Outcome;
		}
	}

	bool bNewAsset = false;
	UTexture2D* Texture = CreateOrUpdateTexture(
		RdcDataTextureImporterPrivate::SanitizeAssetName(AssetName),
		RawRgbaBytes,
		Width,
		Height,
		bNewAsset
	);
	if (Texture == nullptr)
	{
		return Outcome;
	}

	TextureCache.Add(CacheKey, Texture);
	Outcome.Texture = Texture;
	Outcome.Result = bNewAsset
		? ERdcTextureImportResult::Imported
		: ERdcTextureImportResult::Reused;
	Outcome.AssetPath = Texture->GetPathName();
	return Outcome;
}


// ============================================================================
// 缓存键、资产名与路径
// ============================================================================

// 清空导入缓存。
void FRdcDataTextureImporter::ResetCache()
{
	TextureCache.Reset();
}

// 根据源数据生成内容标识。
FString FRdcDataTextureImporter::BuildContentId(const TArray<uint8>& Data) const
{
	FSHAHash Hash;
	FSHA1::HashBuffer(Data.GetData(), Data.Num(), Hash.Hash);
	return Hash.ToString();
}

// 生成资源缓存键。
FString FRdcDataTextureImporter::BuildCacheKey(
	const FString& CacheNamespace,
	const TArray<uint8>& Data,
	int32 Width
) const
{
	return FString::Printf(
		TEXT("%s|%s|%d"),
		*CacheNamespace.ToLower(),
		*BuildContentId(Data),
		Width
	);
}

// 生成数据纹理资产名。
FString FRdcDataTextureImporter::MakeAssetName(
	const FString& ParameterName,
	const FString& DataPath
) const
{
	return RdcDataTextureImporterPrivate::SanitizeAssetName(
		ParameterName + TEXT("_") + FPaths::GetBaseFilename(DataPath)
	);
}

// 生成 UE Package 路径。
FString FRdcDataTextureImporter::MakePackageName(const FString& AssetName) const
{
	return FString::Printf(TEXT("%s/%s"), *AssetRootPath, *AssetName);
}

// 生成 UE 对象路径。
FString FRdcDataTextureImporter::MakeObjectPath(const FString& AssetName) const
{
	const FString PackageName = MakePackageName(AssetName);
	return FString::Printf(TEXT("%s.%s"), *PackageName, *AssetName);
}

// ============================================================================
// UE 纹理资产加载与写入
// ============================================================================

// 加载已存在的纹理资产。
UTexture2D* FRdcDataTextureImporter::LoadExistingTexture(
	const FString& AssetName
) const
{
	return LoadObject<UTexture2D>(
		nullptr,
		*MakeObjectPath(AssetName),
		nullptr,
		LOAD_NoWarn
	);
}

// 创建或更新数据纹理资产。
UTexture2D* FRdcDataTextureImporter::CreateOrUpdateTexture(
	const FString& AssetName,
	const TArray<uint8>& RawRgbaBytes,
	int32 Width,
	int32 Height,
	bool& bOutNewAsset
) const
{
	using namespace RdcDataTextureImporterPrivate;

	bOutNewAsset = false;
	UPackage* Package = LoadOrCreatePackage(MakePackageName(AssetName));
	if (Package == nullptr)
	{
		return nullptr;
	}

	UTexture2D* Texture = LoadExistingTexture(AssetName);
	if (Texture == nullptr)
	{
		Texture = NewObject<UTexture2D>(
			Package,
			*AssetName,
			RF_Public | RF_Standalone
		);
		bOutNewAsset = Texture != nullptr;
	}
	else
	{
		Texture->Modify();
	}
	if (Texture == nullptr)
	{
		return nullptr;
	}

	TArray<uint8> BgraBytes;
	ConvertRgbaToBgra(RawRgbaBytes, BgraBytes);
	Texture->Source.Init(
		Width,
		Height,
		1,
		1,
		TSF_BGRA8,
		BgraBytes.GetData()
	);
	Texture->SRGB = false;
	Texture->CompressionSettings = TC_VectorDisplacementmap;
	Texture->MipGenSettings = TMGS_NoMipmaps;
	Texture->NeverStream = true;
	Texture->Filter = TF_Nearest;
	Texture->AddressX = TA_Clamp;
	Texture->AddressY = TA_Clamp;
	Texture->LODGroup = TEXTUREGROUP_World;
	Texture->PostEditChange();
	Texture->MarkPackageDirty();
	Package->MarkPackageDirty();

	if (bOutNewAsset)
	{
		FAssetRegistryModule::AssetCreated(Texture);
	}
	return Texture;
}
