#pragma once

// 导出协议、材质、网格及运行时数据结构。

#include "CoreMinimal.h"

// ============================================================================
// 平台与材质模式枚举
// ============================================================================

// 平台 / 材质模式

enum class ERdcPlatform : uint8
{
	Unknown,
	PC,
	Mobile
};

// 解析导出平台枚举。
inline ERdcPlatform RdcParsePlatform(const FString& Value)
{
	if (Value.Equals(TEXT("pc"), ESearchCase::IgnoreCase))
	{
		return ERdcPlatform::PC;
	}
	if (Value.Equals(TEXT("mobile"), ESearchCase::IgnoreCase))
	{
		return ERdcPlatform::Mobile;
	}
	return ERdcPlatform::Unknown;
}

// 把平台枚举转换为字符串。
inline FString RdcPlatformToString(ERdcPlatform Platform)
{
	switch (Platform)
	{
	case ERdcPlatform::PC:
		return TEXT("pc");
	case ERdcPlatform::Mobile:
		return TEXT("mobile");
	default:
		return TEXT("unknown");
	}
}

enum class ERdcMaterialMode : uint8
{
	Unknown,
	PC_GBuffer,
	Mobile_FinalColor
};

// 解析材质模式枚举。
inline ERdcMaterialMode RdcParseMaterialMode(const FString& Value)
{
	if (Value.Equals(TEXT("pc_gbuffer"), ESearchCase::IgnoreCase))
	{
		return ERdcMaterialMode::PC_GBuffer;
	}
	if (Value.Equals(TEXT("mobile_final_color"), ESearchCase::IgnoreCase))
	{
		return ERdcMaterialMode::Mobile_FinalColor;
	}
	return ERdcMaterialMode::Unknown;
}

// 把材质模式枚举转换为字符串。
inline FString RdcMaterialModeToString(ERdcMaterialMode Mode)
{
	switch (Mode)
	{
	case ERdcMaterialMode::PC_GBuffer:
		return TEXT("pc_gbuffer");
	case ERdcMaterialMode::Mobile_FinalColor:
		return TEXT("mobile_final_color");
	default:
		return TEXT("unknown");
	}
}

// ============================================================================
// 场景与 draw 描述
// ============================================================================

// 场景描述

struct FRdcDrawDesc
{
	int32 EventId = 0;
	FString MeshJsonPath;
	FString MaterialJsonPath;
};

struct FRdcSceneDesc
{
	FString ScenePath;
	FString SceneDir;
	ERdcPlatform Platform = ERdcPlatform::Unknown;
	TArray<FRdcDrawDesc> Draws;
};

// ============================================================================
// Shader layout 描述
// ============================================================================

// Shader 输入布局

struct FRdcLayoutBufferDesc
{
	int32 Slot = -1;
	FString ResourceType;
	int32 Stride = 0;
	bool bHasStride = false;
};

struct FRdcLayoutTextureDesc
{
	int32 Slot = -1;
	bool bIsDataTexture = false;
};

struct FRdcLayoutSamplerUseDesc
{
	int32 TextureSlot = -1;
	int32 SamplerSlot = -1;
	int32 OwnerSlot = -1;
};

struct FRdcLayoutVaryingDesc
{
	FString InputName;
	FString AttributeName;
	FString ScalarType;
	int32 Components = 0;
};

struct FRdcLayoutFlags
{
	bool bUsesDiscard = false;
};

struct FRdcShaderLayoutDesc
{
	int32 DataTextureWidth = 0;
	ERdcPlatform Platform = ERdcPlatform::Unknown;
	FString ShaderFormat;
	ERdcMaterialMode MaterialMode = ERdcMaterialMode::Unknown;
	FRdcLayoutFlags Flags;
	TArray<int32> ConstantBufferSlots;
	TArray<FRdcLayoutBufferDesc> Buffers;
	TArray<FRdcLayoutTextureDesc> Textures;
	TArray<FRdcLayoutSamplerUseDesc> Samplers;
	TArray<FRdcLayoutVaryingDesc> Varyings;
	TArray<FString> SystemInputs;
};

constexpr int32 RDC_MAX_STATIC_MESH_UV_CHANNELS = 8;
constexpr int32 RDC_MAX_PACKED_UV_SCALARS =
	RDC_MAX_STATIC_MESH_UV_CHANNELS * 2;
// 顶点色提供额外 4 个标量(RGBA)，承接超出 UV 容量的少量属性。
constexpr int32 RDC_VERTEX_COLOR_SCALARS = 4;
constexpr int32 RDC_MAX_PACKED_VARYING_SCALARS =
	RDC_MAX_PACKED_UV_SCALARS + RDC_VERTEX_COLOR_SCALARS;

// 统计 layout 中 varying 占用的标量数。
inline int32 CountRdcVaryingScalars(const FRdcShaderLayoutDesc& Layout)
{
	int32 Count = 0;
	for (const FRdcLayoutVaryingDesc& Varying : Layout.Varyings)
	{
		Count += Varying.Components;
	}
	return Count;
}

// 判断 layout 是否使用 Texture.Load。
inline bool RdcLayoutUsesTextureLoad(const FRdcShaderLayoutDesc& Layout)
{
	return Layout.Textures.ContainsByPredicate(
		[](const FRdcLayoutTextureDesc& Texture)
		{
			return Texture.bIsDataTexture;
		}
	);
}

// 判断材质图是否允许自动连线。
inline bool IsRdcMaterialGraphConnectable(const FRdcShaderLayoutDesc& Layout)
{
	return CountRdcVaryingScalars(Layout) <= RDC_MAX_PACKED_VARYING_SCALARS;
}

// ============================================================================
// Varying 打包描述
// ============================================================================

// Varying 打包

struct FRdcPackedVaryingDesc
{
	FString InputName;
	FString AttributeName;
	FString ScalarType;
	int32 Components = 0;
	int32 ScalarOffset = 0;
};

struct FRdcVaryingPackingLayout
{
	TArray<FRdcPackedVaryingDesc> Varyings;
	int32 ScalarCount = 0;
	int32 UVChannelCount = 1;
	int32 ColorScalarCount = 0; // 落入顶点色的标量数(0~4)，占用 scalar 16~19。
};

// 生成 varying 到 UV/VertexColor 的打包布局。
inline bool BuildRdcVaryingPacking(
	const FRdcShaderLayoutDesc& ShaderLayout,
	FRdcVaryingPackingLayout& OutPacking,
	FString& OutError
)
{
	OutPacking = FRdcVaryingPackingLayout();
	OutError.Reset();

	for (const FRdcLayoutVaryingDesc& Varying : ShaderLayout.Varyings)
	{
		// 按 layout 顺序分配 scalar offset
		FRdcPackedVaryingDesc Packed;
		Packed.InputName = Varying.InputName;
		Packed.AttributeName = Varying.AttributeName;
		Packed.ScalarType = Varying.ScalarType.IsEmpty()
			? TEXT("float")
			: Varying.ScalarType;
		Packed.Components = Varying.Components;
		Packed.ScalarOffset = OutPacking.ScalarCount;
		OutPacking.Varyings.Add(Packed);
		OutPacking.ScalarCount += Varying.Components;
	}

	if (OutPacking.ScalarCount > RDC_MAX_PACKED_VARYING_SCALARS)
	{
		OutError = FString::Printf(
			TEXT("Used varying data needs %d scalar channels, capacity is %d (UV %d + vertex color %d)"),
			OutPacking.ScalarCount,
			RDC_MAX_PACKED_VARYING_SCALARS,
			RDC_MAX_PACKED_UV_SCALARS,
			RDC_VERTEX_COLOR_SCALARS
		);
		return false;
	}

	// 前 16 个标量落 UV(8 通道)，第 16~19 个标量落顶点色 RGBA。
	const int32 UVScalarCount = FMath::Min(
		OutPacking.ScalarCount,
		RDC_MAX_PACKED_UV_SCALARS
	);
	OutPacking.UVChannelCount = FMath::Max(1, (UVScalarCount + 1) / 2);
	OutPacking.ColorScalarCount = FMath::Max(
		0,
		OutPacking.ScalarCount - RDC_MAX_PACKED_UV_SCALARS
	);
	return true;
}

// ============================================================================
// 材质资源描述
// ============================================================================

// 材质描述

struct FRdcSamplerDesc
{
	int32 Slot = -1;
	TArray<FString> Filter;
	TArray<FString> Address;
	float Anisotropy = 1.0f;
};

struct FRdcTextureSlotDesc
{
	FString ParameterName;
	int32 Slot = -1;
	FString AbsTexturePath;
	bool bSRGB = false;
	bool bIsDataTexture = false;
	bool bNoMipmaps = false;
	bool bHasSampler = false;
	FRdcSamplerDesc Sampler;
};

struct FRdcConstantBufferDesc
{
	int32 Slot = -1;
	FString AbsDataPath;
};

struct FRdcBufferDataDesc
{
	FString ParameterName;
	int32 Slot = -1;
	FString AbsDataPath;
};

struct FRdcMaterialDesc
{
	int32 EventId = 0;
	bool bConnectGraph = true; // UE 根据 Load 与 varying 容量决定是否连线。
	bool bMasked = false;
	FString MaterialJsonPath;
	FString MeshJsonPath;
	FString ShaderHlslPath;
	FString LayoutJsonPath;
	TArray<FRdcConstantBufferDesc> ConstantBuffers;
	TArray<FRdcBufferDataDesc> Buffers;
	TArray<FRdcTextureSlotDesc> Textures;
	FRdcShaderLayoutDesc Layout;
};

// ============================================================================
// 网格 JSON 描述
// ============================================================================

// 网格描述

struct FRdcAttributeDesc
{
	int32 ComponentCount = 0;
	FString ScalarType;
	int32 ByteOffset = 0;
	int32 Count = 0;
};

struct FRdcMeshDesc
{
	int32 EventId = 0;
	ERdcPlatform Platform = ERdcPlatform::Unknown;
	int32 VertexCount = 0;
	int32 InstanceCount = 1;
	FString MeshJsonPath;
	FString BinPath;
	TMap<FString, FRdcAttributeDesc> Attributes;
};

// ============================================================================
// 网格二进制与合并数据
// ============================================================================

// 网格二进制

struct FRdcRawAttributeData
{
	int32 ComponentCount = 0;
	FString ScalarType;
	TArray<uint32> RawValues;
};

struct FRdcMeshData
{
	TArray<FVector> Positions;
	TArray<FVector> Tangents;
	TArray<float> BinormalSigns;
	TArray<FVector> Normals;
	TArray<FVector2D> UV0;
	TMap<FString, FRdcRawAttributeData> DynamicAttributes;
};

// 合并后的 StaticMesh 数据(同一 draw 的所有 instances 合并为一个 mesh)

struct FRdcStaticMeshBuildData
{
	int32 EventId = 0;
	int32 InstanceCount = 1;
	FVector Center = FVector::ZeroVector;
	TArray<FVector> LocalPositions;
	TArray<FVector> Tangents;
	TArray<float> BinormalSigns;
	TArray<FVector> Normals;
	TArray<TArray<FVector2D>> UVChannels;
	// 当 varying 标量超过 16 时，溢出的 4 个标量(scalar 16~19)写入顶点色 RGBA。
	bool bUsesVertexColor = false;
	TArray<FLinearColor> VertexColors;
	TArray<int32> Triangles;
};

// 生成 mesh 和 actor 的统一名称。
inline FString MakeRdcEntityName(int32 EventId, int32 InstanceCount)
{
	return InstanceCount > 1
		? FString::Printf(TEXT("eid_%d_inst%d"), EventId, InstanceCount)
		: FString::Printf(TEXT("eid_%d"), EventId);
}
