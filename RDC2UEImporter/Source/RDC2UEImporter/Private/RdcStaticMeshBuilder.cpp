// 将 PostVS 顶点数据打包为 UE StaticMesh。
#include "RdcStaticMeshBuilder.h"

#include "RdcAssetUtils.h"

#include "AssetRegistry/AssetRegistryModule.h"
#include "Engine/StaticMesh.h"
#include "Materials/Material.h"
#include "Materials/MaterialInterface.h"
#include "MeshDescription.h"
#include "StaticMeshAttributes.h"
#include "UObject/Package.h"

DEFINE_LOG_CATEGORY_STATIC(LogRdcStaticMeshBuilder, Fatal, All);


// ============================================================================
// 私有网格工具
// ============================================================================

namespace RdcStaticMeshBuilderPrivate
{
	// 检查 mesh 是否具备完整标准属性。
	static bool HasCompleteStandardData(
		const FRdcMeshDesc& MeshDesc,
		const FRdcMeshData& MeshData
	)
	{
		const int32 VertexCount = MeshDesc.VertexCount;
		return
			VertexCount > 0 &&
			MeshData.Positions.Num() == VertexCount &&
			MeshData.Tangents.Num() == VertexCount &&
			MeshData.BinormalSigns.Num() == VertexCount &&
			MeshData.Normals.Num() == VertexCount &&
			MeshData.UV0.Num() == VertexCount;
	}

	// 判断属性是否为标量类型。
	static bool IsScalarType(
		const FString& Value,
		const TCHAR* Expected
	)
	{
		return Value.Equals(Expected, ESearchCase::IgnoreCase);
	}

	// 检查动态属性是否可安全打包。
	static bool ValidateDynamicAttributes(
		const FRdcMeshData& MeshData,
		const FRdcVaryingPackingLayout& Packing,
		FString& OutError
	)
	{
		// reader 已保证每个动态属性的分量数与 size 一致，这里只确认它存在。
		for (const FRdcPackedVaryingDesc& Packed : Packing.Varyings)
		{
			if (MeshData.DynamicAttributes.Find(Packed.AttributeName) == nullptr)
			{
				OutError = FString::Printf(
					TEXT("Missing dynamic mesh attribute: %s"),
					*Packed.AttributeName
				);
				return false;
			}
		}

		return true;
	}

	// 解码打包到 uint 的标量值。
	static float DecodePackedScalar(
		uint32 RawValue,
		const FString& ScalarType
	)
	{
		if (IsScalarType(ScalarType, TEXT("uint")))
		{
			return static_cast<float>(RawValue);
		}

		if (IsScalarType(ScalarType, TEXT("int")))
		{
			return static_cast<float>(static_cast<int32>(RawValue));
		}

		float Value = 0.0f;
		FMemory::Memcpy(&Value, &RawValue, sizeof(float));
		return Value;
	}

	// 把标量写入打包存储槽。
	static void SetPackedScalar(
		TArray<FVector2D>& VertexUVs,
		FLinearColor& VertexColor,
		int32 ScalarIndex,
		float Value
	)
	{
		// scalar 0~15 → UV0~7 的 XY；scalar 16~19 → 顶点色 RGBA。
		if (ScalarIndex >= RDC_MAX_PACKED_UV_SCALARS)
		{
			VertexColor.Component(ScalarIndex - RDC_MAX_PACKED_UV_SCALARS) = Value;
			return;
		}

		const int32 UVChannel = ScalarIndex / 2;
		const bool bWriteY = (ScalarIndex & 1) != 0;

		if (bWriteY)
		{
			VertexUVs[UVChannel].Y = Value;
		}
		else
		{
			VertexUVs[UVChannel].X = Value;
		}
	}

	using RdcAssetUtils::LoadOrCreatePackage;
}


// ============================================================================
// MeshDescription 数据构建
// ============================================================================

// 从导出数据构建 UE MeshDescription。
bool FRdcStaticMeshBuilder::BuildMeshData(
	const FRdcMeshDesc& MeshDesc,
	const FRdcMeshData& MeshData,
	const FRdcShaderLayoutDesc* ShaderLayout,
	FRdcStaticMeshBuildData& OutBuildData
)
{
	using namespace RdcStaticMeshBuilderPrivate;

	OutBuildData = FRdcStaticMeshBuildData();

	if (!HasCompleteStandardData(MeshDesc, MeshData))
	{
		UE_LOG(
			LogRdcStaticMeshBuilder,
			Warning,
			TEXT("[RDC2UE][Mesh] Incomplete standard mesh data. eid=%d"),
			MeshDesc.EventId
		);
		return false;
	}

	FRdcVaryingPackingLayout Packing;
	FString PackingError;
	if (ShaderLayout != nullptr)
	{
		if (!BuildRdcVaryingPacking(*ShaderLayout, Packing, PackingError) ||
			!ValidateDynamicAttributes(MeshData, Packing, PackingError))
		{
			UE_LOG(
				LogRdcStaticMeshBuilder,
				Warning,
				TEXT("[RDC2UE][Mesh] Varying packing failed. eid=%d reason=%s"),
				MeshDesc.EventId,
				*PackingError
			);
			return false;
		}

		UE_LOG(
			LogRdcStaticMeshBuilder,
			Log,
			TEXT("[RDC2UE][Mesh] Varying packing. eid=%d platform=%s mode=%s scalars=%d uvChannels=%d colorScalars=%d"),
			MeshDesc.EventId,
			*RdcPlatformToString(ShaderLayout->Platform),
			*RdcMaterialModeToString(ShaderLayout->MaterialMode),
			Packing.ScalarCount,
			Packing.UVChannelCount,
			Packing.ColorScalarCount
		);

		for (const FRdcPackedVaryingDesc& Packed : Packing.Varyings)
		{
			UE_LOG(
				LogRdcStaticMeshBuilder,
				Log,
				TEXT("[RDC2UE][Mesh]   varying %s <- %s type=%s components=%d scalarOffset=%d"),
				*Packed.InputName,
				*Packed.AttributeName,
				*Packed.ScalarType,
				Packed.Components,
				Packed.ScalarOffset
			);
		}
	}

	// 同一 draw 的所有 instances 顶点在导出时已顺序拼入同一 bin，
	// 这里直接覆盖整段顶点 [0, VertexCount) 即合并为单个 mesh。
	const int32 VertexCount = MeshDesc.VertexCount;
	if (VertexCount <= 0 || VertexCount % 3 != 0)
	{
		UE_LOG(
			LogRdcStaticMeshBuilder,
			Warning,
			TEXT("[RDC2UE][Mesh] Invalid vertex count. eid=%d count=%d"),
			MeshDesc.EventId,
			VertexCount
		);
		return false;
	}

	FBox Bounds(ForceInit);
	for (int32 VertexIndex = 0; VertexIndex < VertexCount; ++VertexIndex)
	{
		Bounds += MeshData.Positions[VertexIndex];
	}

	if (!Bounds.IsValid)
	{
		UE_LOG(
			LogRdcStaticMeshBuilder,
			Warning,
			TEXT("[RDC2UE][Mesh] Invalid mesh bounds. eid=%d"),
			MeshDesc.EventId
		);
		return false;
	}

	OutBuildData.EventId = MeshDesc.EventId;
	OutBuildData.InstanceCount = MeshDesc.InstanceCount;
	OutBuildData.Center = Bounds.GetCenter();

	OutBuildData.LocalPositions.Reserve(VertexCount);
	OutBuildData.Tangents.Reserve(VertexCount);
	OutBuildData.BinormalSigns.Reserve(VertexCount);
	OutBuildData.Normals.Reserve(VertexCount);
	OutBuildData.Triangles.Reserve(VertexCount);
	OutBuildData.UVChannels.SetNum(Packing.UVChannelCount);

	OutBuildData.bUsesVertexColor = Packing.ColorScalarCount > 0;
	if (OutBuildData.bUsesVertexColor)
	{
		OutBuildData.VertexColors.Reserve(VertexCount);
	}

	for (TArray<FVector2D>& UVChannel : OutBuildData.UVChannels)
	{
		UVChannel.Reserve(VertexCount);
	}

	for (int32 VertexIndex = 0; VertexIndex < VertexCount; ++VertexIndex)
	{
		OutBuildData.LocalPositions.Add(
			MeshData.Positions[VertexIndex] - OutBuildData.Center
		);
		OutBuildData.Tangents.Add(MeshData.Tangents[VertexIndex]);
		OutBuildData.BinormalSigns.Add(MeshData.BinormalSigns[VertexIndex]);
		OutBuildData.Normals.Add(MeshData.Normals[VertexIndex]);

		TArray<FVector2D> PackedUVs;
		PackedUVs.Init(FVector2D::ZeroVector, Packing.UVChannelCount);
		FLinearColor PackedColor(0.0f, 0.0f, 0.0f, 0.0f);

		if (Packing.Varyings.Num() == 0)
		{
			PackedUVs[0] = MeshData.UV0[VertexIndex];
		}
		else
		{
			for (const FRdcPackedVaryingDesc& Packed : Packing.Varyings)
			{
				const FRdcRawAttributeData& Attribute =
					MeshData.DynamicAttributes.FindChecked(Packed.AttributeName);
				const int32 SourceBase = VertexIndex * Packed.Components;

				for (int32 Component = 0; Component < Packed.Components; ++Component)
				{
					const float Value = DecodePackedScalar(
						Attribute.RawValues[SourceBase + Component],
						Packed.ScalarType
					);
					SetPackedScalar(
						PackedUVs,
						PackedColor,
						Packed.ScalarOffset + Component,
						Value
					);
				}
			}
		}

		for (int32 UVChannel = 0;
			UVChannel < Packing.UVChannelCount;
			++UVChannel)
		{
			OutBuildData.UVChannels[UVChannel].Add(PackedUVs[UVChannel]);
		}

		if (OutBuildData.bUsesVertexColor)
		{
			OutBuildData.VertexColors.Add(PackedColor);
		}
	}

	for (int32 VertexIndex = 0; VertexIndex < VertexCount; ++VertexIndex)
	{
		OutBuildData.Triangles.Add(VertexIndex);
	}

	return true;
}


// ============================================================================
// StaticMesh 资产创建与写入
// ============================================================================

// 创建或更新 StaticMesh 资产。
UStaticMesh* FRdcStaticMeshBuilder::CreateStaticMeshAsset(
	const FRdcStaticMeshBuildData& BuildData,
	const FString& AssetRootPath,
	UMaterialInterface* PreviewMaterial
)
{
	using namespace RdcStaticMeshBuilderPrivate;

	const int32 VertexCount = BuildData.LocalPositions.Num();
	bool bValidUVs =
		BuildData.UVChannels.Num() > 0 &&
		BuildData.UVChannels.Num() <= RDC_MAX_STATIC_MESH_UV_CHANNELS;
	for (const TArray<FVector2D>& UVChannel : BuildData.UVChannels)
	{
		bValidUVs = bValidUVs && UVChannel.Num() == VertexCount;
	}

	if (VertexCount == 0 ||
		VertexCount % 3 != 0 ||
		BuildData.Tangents.Num() != VertexCount ||
		BuildData.BinormalSigns.Num() != VertexCount ||
		BuildData.Normals.Num() != VertexCount ||
		!bValidUVs)
	{
		UE_LOG(
			LogRdcStaticMeshBuilder,
			Warning,
			TEXT("[RDC2UE][Mesh] Invalid build arrays. eid=%d"),
			BuildData.EventId
		);
		return nullptr;
	}

	const FString AssetName = FString::Printf(
		TEXT("SM_%s"),
		*MakeRdcEntityName(BuildData.EventId, BuildData.InstanceCount)
	);
	const FString PackageName = FString::Printf(
		TEXT("%s/%s"),
		*AssetRootPath,
		*AssetName
	);

	UPackage* Package = LoadOrCreatePackage(PackageName);
	if (Package == nullptr)
	{
		UE_LOG(
			LogRdcStaticMeshBuilder,
			Warning,
			TEXT("[RDC2UE][Mesh] Failed to create package: %s"),
			*PackageName
		);
		return nullptr;
	}

	UStaticMesh* StaticMesh = FindObject<UStaticMesh>(Package, *AssetName);
	const bool bNewAsset = StaticMesh == nullptr;

	if (bNewAsset)
	{
		StaticMesh = NewObject<UStaticMesh>(
			Package,
			*AssetName,
			RF_Public | RF_Standalone
		);
	}
	else
	{
		StaticMesh->Modify();
	}

	if (StaticMesh == nullptr)
	{
		UE_LOG(
			LogRdcStaticMeshBuilder,
			Warning,
			TEXT("[RDC2UE][Mesh] Failed to create StaticMesh object: %s"),
			*PackageName
		);
		return nullptr;
	}

	FMeshDescription MeshDescription;
	FStaticMeshAttributes Attributes(MeshDescription);
	Attributes.Register();

	TVertexAttributesRef<FVector> VertexPositions =
		Attributes.GetVertexPositions();
	TVertexInstanceAttributesRef<FVector> VertexNormals =
		Attributes.GetVertexInstanceNormals();
	TVertexInstanceAttributesRef<FVector> VertexTangents =
		Attributes.GetVertexInstanceTangents();
	TVertexInstanceAttributesRef<float> VertexBinormalSigns =
		Attributes.GetVertexInstanceBinormalSigns();
	TVertexInstanceAttributesRef<FVector2D> VertexUVs =
		Attributes.GetVertexInstanceUVs();
	TVertexInstanceAttributesRef<FVector4> VertexColors =
		Attributes.GetVertexInstanceColors();
	TPolygonGroupAttributesRef<FName> PolygonGroupNames =
		Attributes.GetPolygonGroupMaterialSlotNames();

	VertexUVs.SetNumIndices(BuildData.UVChannels.Num());

	const bool bWriteVertexColor =
		BuildData.bUsesVertexColor &&
		BuildData.VertexColors.Num() == VertexCount;

	const FName MaterialSlotName(TEXT("RDCMaterial"));
	const FPolygonGroupID PolygonGroupId = MeshDescription.CreatePolygonGroup();
	PolygonGroupNames[PolygonGroupId] = MaterialSlotName;

	TArray<FVertexID> VertexIds;
	VertexIds.Reserve(VertexCount);

	for (const FVector& Position : BuildData.LocalPositions)
	{
		const FVertexID VertexId = MeshDescription.CreateVertex();
		VertexPositions[VertexId] = Position;
		VertexIds.Add(VertexId);
	}

	for (int32 TriangleStart = 0;
		TriangleStart < BuildData.Triangles.Num();
		TriangleStart += 3)
	{
		TArray<FVertexInstanceID> Triangle;
		Triangle.Reserve(3);

		for (int32 Corner = 0; Corner < 3; ++Corner)
		{
			const int32 VertexIndex = BuildData.Triangles[TriangleStart + Corner];
			if (!VertexIds.IsValidIndex(VertexIndex))
			{
				UE_LOG(
					LogRdcStaticMeshBuilder,
					Warning,
					TEXT("[RDC2UE][Mesh] Triangle index is out of range. eid=%d"),
					BuildData.EventId
				);
				return nullptr;
			}

			const FVertexInstanceID VertexInstanceId =
				MeshDescription.CreateVertexInstance(VertexIds[VertexIndex]);

			VertexNormals[VertexInstanceId] =
				BuildData.Normals[VertexIndex].GetSafeNormal();
			VertexTangents[VertexInstanceId] =
				BuildData.Tangents[VertexIndex].GetSafeNormal();
			VertexBinormalSigns[VertexInstanceId] =
				BuildData.BinormalSigns[VertexIndex];

			for (int32 UVChannel = 0;
				UVChannel < BuildData.UVChannels.Num();
				++UVChannel)
			{
				VertexUVs.Set(
					VertexInstanceId,
					UVChannel,
					BuildData.UVChannels[UVChannel][VertexIndex]
				);
			}

			if (bWriteVertexColor)
			{
				const FLinearColor& Color = BuildData.VertexColors[VertexIndex];
				VertexColors[VertexInstanceId] =
					FVector4(Color.R, Color.G, Color.B, Color.A);
			}

			Triangle.Add(VertexInstanceId);
		}

		MeshDescription.CreatePolygon(PolygonGroupId, Triangle);
	}

	StaticMesh->SetNumSourceModels(1);
	FStaticMeshSourceModel& SourceModel = StaticMesh->GetSourceModel(0);
	SourceModel.BuildSettings.bRecomputeNormals = false;
	SourceModel.BuildSettings.bRecomputeTangents = false;
	SourceModel.BuildSettings.bUseMikkTSpace = false;
	SourceModel.BuildSettings.bGenerateLightmapUVs = false;
	SourceModel.BuildSettings.bRemoveDegenerates = false;
	SourceModel.BuildSettings.bUseFullPrecisionUVs = true;

	UMaterialInterface* Material = PreviewMaterial != nullptr
		? PreviewMaterial
		: UMaterial::GetDefaultMaterial(MD_Surface);

	StaticMesh->GetStaticMaterials().Reset();
	StaticMesh->GetStaticMaterials().Add(
		FStaticMaterial(
			Material,
			MaterialSlotName,
			MaterialSlotName
		)
	);

	TArray<const FMeshDescription*> MeshDescriptions;
	MeshDescriptions.Add(&MeshDescription);

	UStaticMesh::FBuildMeshDescriptionsParams BuildParams;
	BuildParams.bBuildSimpleCollision = false;
	BuildParams.bCommitMeshDescription = false;
	StaticMesh->BuildFromMeshDescriptions(MeshDescriptions, BuildParams);

	if (bNewAsset)
	{
		FAssetRegistryModule::AssetCreated(StaticMesh);
	}

	Package->MarkPackageDirty();


	return StaticMesh;
}
