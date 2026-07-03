// 创建材质节点图、连接 Custom 输入输出并生成材质实例。
#include "RdcMaterialBuilder.h"

#include "RdcAssetUtils.h"

#include "AssetRegistryModule.h"
#include "Engine/Texture2D.h"
#include "Materials/Material.h"
#include "Materials/MaterialExpressionAppendVector.h"
#include "Materials/MaterialExpressionComponentMask.h"
#include "Materials/MaterialExpressionConstant.h"
#include "Materials/MaterialExpressionCustom.h"
#include "Materials/MaterialExpressionTextureCoordinate.h"
#include "Materials/MaterialExpressionTextureObjectParameter.h"
#include "Materials/MaterialExpressionTwoSidedSign.h"
#include "Materials/MaterialExpressionVertexColor.h"
#include "Materials/MaterialInstanceConstant.h"
#include "Misc/Crc.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "Runtime/Launch/Resources/Version.h"

DEFINE_LOG_CATEGORY_STATIC(LogRdcMaterialBuilder, Fatal, All);


// ============================================================================
// 私有材质节点与命名工具
// ============================================================================

namespace RdcMaterialBuilderPrivate
{
	struct FTextureInput
	{
		FString Name;
		UTexture2D* Texture = nullptr;
		bool bSRGB = false;
	};

	// 规范化 UE 资产名称。
	static FString SanitizeAssetName(FString Value)
	{
		return RdcAssetUtils::SanitizeName(MoveTemp(Value), TEXT("RdcMaterial"));
	}

	// 判断是否为 Mobile final color 材质。
	static bool IsMobileFinalColorMaterial(const FRdcMaterialDesc& MaterialDesc)
	{
		return
			MaterialDesc.Layout.MaterialMode == ERdcMaterialMode::Mobile_FinalColor ||
			MaterialDesc.Layout.Platform == ERdcPlatform::Mobile;
	}

	// 判断材质是否需要连接 OpacityMask。
	static bool UsesOpacityMask(const FRdcMaterialDesc& MaterialDesc)
	{
		// Mobile 的 Masked 由导出侧结合 discard / Depth Equal / alpha 候选统一判断。
		// 不再单独用 usesDiscard 兜底，避免 dither discard 把普通材质误判为 Masked。
		if (IsMobileFinalColorMaterial(MaterialDesc))
		{
			return MaterialDesc.bMasked;
		}
		return MaterialDesc.bMasked || MaterialDesc.Layout.Flags.bUsesDiscard;
	}

	// 设置材质的单一 Shading Model。
	static void SetSingleShadingModel(UMaterial* Material, EMaterialShadingModel ShadingModel)
	{
		if (Material == nullptr)
		{
			return;
		}

#if ENGINE_MAJOR_VERSION > 4 || (ENGINE_MAJOR_VERSION == 4 && ENGINE_MINOR_VERSION >= 25)
		Material->SetShadingModel(ShadingModel);
#else
		Material->ShadingModel = ShadingModel;
#endif
	}

	// 生成材质变体标签。
	static FString MakeMaterialVariantTag(const FRdcMaterialDesc& MaterialDesc)
	{
		return FString::Printf(
			TEXT("%s_%s"),
			*RdcPlatformToString(MaterialDesc.Layout.Platform),
			*RdcMaterialModeToString(MaterialDesc.Layout.MaterialMode)
		);
	}

	// 计算文件 CRC 用于稳定命名。
	static uint32 ComputeFileCrc(const FString& FilePath)
	{
		FString Text;
		return FFileHelper::LoadFileToString(Text, *FilePath)
			? FCrc::StrCrc32(*Text)
			: FCrc::StrCrc32(*FilePath);
	}

	using RdcAssetUtils::MakePackageName;
	using RdcAssetUtils::MakeObjectPath;
	using RdcAssetUtils::LoadOrCreatePackage;

	// 查找 Custom 节点所需的输入纹理。
	static UTexture2D* FindInputTexture(
		const TMap<FString, TWeakObjectPtr<UTexture2D>>& InputTextures,
		const FString& ParameterName
	)
	{
		const TWeakObjectPtr<UTexture2D>* Texture = InputTextures.Find(ParameterName);
		return Texture != nullptr && Texture->IsValid()
			? Texture->Get()
			: nullptr;
	}

	// 收集所有输入纹理
	// 收集材质 Custom 节点纹理输入。
	static bool CollectTextureInputs(
		const FRdcMaterialDesc& MaterialDesc,
		const TMap<FString, TWeakObjectPtr<UTexture2D>>& InputTextures,
		bool bRequireTextures,
		TArray<FTextureInput>& OutInputs,
		FString& OutError
	)
	{
		OutInputs.Reset();

		TMap<int32, const FRdcTextureSlotDesc*> TextureBySlot;
		for (const FRdcTextureSlotDesc& Texture : MaterialDesc.Textures)
		{
			TextureBySlot.Add(Texture.Slot, &Texture);
		}

		// Textures（Layout 已在 ReadShaderLayoutJson::SortLayout 中按 Slot 排序）
		for (const FRdcLayoutTextureDesc& LayoutTexture : MaterialDesc.Layout.Textures)
		{
			FTextureInput Input;
			Input.Name = FString::Printf(TEXT("T%d"), LayoutTexture.Slot);
			Input.Texture = FindInputTexture(InputTextures, Input.Name);
			if (const FRdcTextureSlotDesc* const* Desc =
				TextureBySlot.Find(LayoutTexture.Slot))
			{
				Input.bSRGB = (*Desc)->bSRGB;
			}
			OutInputs.Add(Input);
		}

		// Constant Buffer
		if (MaterialDesc.Layout.ConstantBufferSlots.Num() > 0)
		{
			FTextureInput Input;
			Input.Name = TEXT("CBData");
			Input.Texture = FindInputTexture(InputTextures, Input.Name);
			OutInputs.Add(Input);
		}

		// Texture Buffers（Layout 已排序）
		for (const FRdcLayoutBufferDesc& LayoutBuffer : MaterialDesc.Layout.Buffers)
		{
			FTextureInput Input;
			Input.Name = FString::Printf(TEXT("T%dData"), LayoutBuffer.Slot);
			Input.Texture = FindInputTexture(InputTextures, Input.Name);
			OutInputs.Add(Input);
		}

		if (bRequireTextures)
		{
			for (const FTextureInput& Input : OutInputs)
			{
				if (Input.Texture == nullptr)
				{
					OutError = FString::Printf(
						TEXT("Missing imported texture input: %s"),
						*Input.Name
					);
					return false;
				}
			}
		}
		return true;
	}

	// 向材质中添加表达式节点。
	static void AddExpression(
		UMaterial* Material,
		UMaterialExpression* Expression,
		int32 EditorX,
		int32 EditorY
	)
	{
		Expression->MaterialExpressionEditorX = EditorX;
		Expression->MaterialExpressionEditorY = EditorY;
		Material->Expressions.Add(Expression);
	}

	// 添加自定义输入
	// 添加 Custom 节点输入引脚。
	static void AddCustomInput(
		UMaterialExpressionCustom* Custom,
		const FString& InputName,
		UMaterialExpression* SourceExpression
	)
	{
		FCustomInput Input;
		Input.InputName = FName(*InputName);
		Input.Input.Connect(0, SourceExpression);
		Custom->Inputs.Add(Input);
	}

	// 创建 Custom 节点额外输出。
	static int32 BuildCustomOutputs(UMaterialExpressionCustom* Custom)
	{
#if WITH_EDITORONLY_DATA
		Custom->Outputs.Reset(Custom->AdditionalOutputs.Num() + 1);
		Custom->bShowOutputNameOnPin = Custom->AdditionalOutputs.Num() > 0;
		Custom->Outputs.Add(FExpressionOutput(
			Custom->AdditionalOutputs.Num() > 0 ? TEXT("return") : TEXT("")
		));
		for (const FCustomOutput& Output : Custom->AdditionalOutputs)
		{
			if (!Output.OutputName.IsNone())
			{
				Custom->Outputs.Add(FExpressionOutput(Output.OutputName));
			}
		}
		return Custom->Outputs.Num();
#else
		return 0;
#endif
	}

	// 提取 Custom 输出的单个分量。
	static UMaterialExpressionComponentMask* CreateOutputComponent(
		UMaterial* Material,
		UMaterialExpressionCustom* Custom,
		int32 OutputIndex,
		int32 ComponentIndex,
		int32 EditorY
	)
	{
		UMaterialExpressionComponentMask* Mask =
			NewObject<UMaterialExpressionComponentMask>(Material);
		if (Mask == nullptr)
		{
			return nullptr;
		}

		Mask->Input.Connect(OutputIndex, Custom);
		Mask->R = ComponentIndex == 0;
		Mask->G = ComponentIndex == 1;
		Mask->B = ComponentIndex == 2;
		Mask->A = ComponentIndex == 3;
		AddExpression(Material, Mask, 260, EditorY);
		return Mask;
	}

	// 从 Custom 输出构建向量遮罩。
	static UMaterialExpressionComponentMask* CreateOutputMask(
		UMaterial* Material,
		UMaterialExpressionCustom* Custom,
		int32 OutputIndex,
		bool bR,
		bool bG,
		bool bB,
		bool bA,
		int32 EditorY
	)
	{
		UMaterialExpressionComponentMask* Mask =
			NewObject<UMaterialExpressionComponentMask>(Material);
		if (Mask == nullptr)
		{
			return nullptr;
		}

		Mask->Input.Connect(OutputIndex, Custom);
		Mask->R = bR;
		Mask->G = bG;
		Mask->B = bB;
		Mask->A = bA;
		AddExpression(Material, Mask, 260, EditorY);
		return Mask;
	}

	// 判断 varying 类型是否可打包。
	static bool IsSupportedVaryingType(const FString& ScalarType)
	{
		return
			ScalarType.IsEmpty() ||
			ScalarType.Equals(TEXT("float"), ESearchCase::IgnoreCase) ||
			ScalarType.Equals(TEXT("int"), ESearchCase::IgnoreCase) ||
			ScalarType.Equals(TEXT("uint"), ESearchCase::IgnoreCase);
	}

	// 从 UV 通道读取一个打包标量。
	static UMaterialExpression* CreatePackedScalarExpression(
		UMaterial* Material,
		UMaterialExpressionTextureCoordinate* TextureCoordinate,
		bool bUseY,
		int32 EditorX,
		int32 EditorY
	)
	{
		UMaterialExpressionComponentMask* Mask =
			NewObject<UMaterialExpressionComponentMask>(Material);
		if (Mask == nullptr)
		{
			return nullptr;
		}

		Mask->Input.Connect(0, TextureCoordinate);
		Mask->R = bUseY ? 0 : 1;
		Mask->G = bUseY ? 1 : 0;
		Mask->B = 0;
		Mask->A = 0;
		AddExpression(Material, Mask, EditorX, EditorY);
		return Mask;
	}

	// 从顶点色提取单个标量(scalar 16~19 → RGBA 的一个分量)。
	// 从 VertexColor 读取一个打包标量。
	static UMaterialExpression* CreatePackedColorScalarExpression(
		UMaterial* Material,
		UMaterialExpressionVertexColor* VertexColor,
		int32 ColorComponent,
		int32 EditorX,
		int32 EditorY
	)
	{
		UMaterialExpressionComponentMask* Mask =
			NewObject<UMaterialExpressionComponentMask>(Material);
		if (Mask == nullptr)
		{
			return nullptr;
		}

		// VertexColor 的第 0 个输出是 RGB(float3)，不能从这里读取 A。
		// 直接连接独立 R/G/B/A 输出 pin，再统一作为单标量返回。
		Mask->Input.Connect(ColorComponent + 1, VertexColor);
		Mask->R = true;
		Mask->G = false;
		Mask->B = false;
		Mask->A = false;
		AddExpression(Material, Mask, EditorX, EditorY);
		return Mask;
	}

	// 批量追加材质表达式节点。
	static UMaterialExpression* AppendExpressions(
		UMaterial* Material,
		UMaterialExpression* A,
		UMaterialExpression* B,
		int32 EditorX,
		int32 EditorY
	)
	{
		UMaterialExpressionAppendVector* Append =
			NewObject<UMaterialExpressionAppendVector>(Material);
		if (Append == nullptr)
		{
			return nullptr;
		}

		Append->A.Connect(0, A);
		Append->B.Connect(0, B);
		AddExpression(Material, Append, EditorX, EditorY);
		return Append;
	}

	// 构建顶点输入表达式
	// 构建传入 Custom 节点的打包 varying 表达式。
	static UMaterialExpression* BuildPackedVaryingExpression(
		UMaterial* Material,
		const FRdcPackedVaryingDesc& Packed,
		const TArray<UMaterialExpressionTextureCoordinate*>& TextureCoordinates,
		UMaterialExpressionVertexColor* VertexColor,
		int32 EditorY,
		FString& OutError
	)
	{
		TArray<UMaterialExpression*> Scalars;
		Scalars.Reserve(Packed.Components);

		for (int32 Component = 0; Component < Packed.Components; ++Component)
		{
			const int32 ScalarIndex = Packed.ScalarOffset + Component;
			UMaterialExpression* Scalar = nullptr;

			if (ScalarIndex >= RDC_MAX_PACKED_UV_SCALARS)
			{
				// scalar 16~19 来自 VertexColor
				const int32 ColorComponent = ScalarIndex - RDC_MAX_PACKED_UV_SCALARS;
				if (VertexColor == nullptr || ColorComponent >= RDC_VERTEX_COLOR_SCALARS)
				{
					OutError = FString::Printf(
						TEXT("Packed varying vertex-color lane is invalid: %s"),
						*Packed.InputName
					);
					return nullptr;
				}
				Scalar = CreatePackedColorScalarExpression(
					Material,
					VertexColor,
					ColorComponent,
					-520,
					EditorY + Component * 42
				);
			}
			else
			{
				const int32 UVChannel = ScalarIndex / 2;
				if (!TextureCoordinates.IsValidIndex(UVChannel))
				{
					OutError = FString::Printf(
						TEXT("Packed varying UV channel is invalid: %s"),
						*Packed.InputName
					);
					return nullptr;
				}

				Scalar = CreatePackedScalarExpression(
					Material,
					TextureCoordinates[UVChannel],
					(ScalarIndex & 1) != 0,
					-520,
					EditorY + Component * 42
				);
			}

			if (Scalar == nullptr)
			{
				OutError = FString::Printf(
					TEXT("Failed to create packed varying component: %s"),
					*Packed.InputName
				);
				return nullptr;
			}
			Scalars.Add(Scalar);
		}

		if (Scalars.Num() == 1)
		{
			return Scalars[0];
		}

		UMaterialExpression* FirstPair = AppendExpressions(
			Material,
			Scalars[0],
			Scalars[1],
			-330,
			EditorY
		);
		if (FirstPair == nullptr || Scalars.Num() == 2)
		{
			return FirstPair;
		}

		if (Scalars.Num() == 3)
		{
			return AppendExpressions(
				Material,
				FirstPair,
				Scalars[2],
				-150,
				EditorY
			);
		}

		UMaterialExpression* SecondPair = AppendExpressions(
			Material,
			Scalars[2],
			Scalars[3],
			-330,
			EditorY + 84
		);
		return SecondPair != nullptr
			? AppendExpressions(Material, FirstPair, SecondPair, -150, EditorY)
			: nullptr;
	}
}


// ============================================================================
// 构造、校验与公开入口
// ============================================================================

// 初始化材质构建器路径和缓存。
FRdcMaterialBuilder::FRdcMaterialBuilder(
	const FString& InMasterAssetRootPath,
	const FString& InInstanceAssetRootPath
)
	: MasterAssetRootPath(InMasterAssetRootPath)
	, InstanceAssetRootPath(InInstanceAssetRootPath)
{
	MasterAssetRootPath.RemoveFromEnd(TEXT("/"));
	InstanceAssetRootPath.RemoveFromEnd(TEXT("/"));
}

// 检查材质描述是否可用于构建。
bool FRdcMaterialBuilder::ValidateMaterialDesc(
	const FRdcMaterialDesc& MaterialDesc,
	FString& OutError
) const
{
	using namespace RdcMaterialBuilderPrivate;

	OutError.Reset();
	if (MaterialDesc.ShaderHlslPath.IsEmpty() ||
		!FPaths::FileExists(MaterialDesc.ShaderHlslPath))
	{
		OutError = FString::Printf(
			TEXT("Shader HLSL does not exist: %s"),
			*MaterialDesc.ShaderHlslPath
		);
		return false;
	}
	if (MaterialDesc.Layout.DataTextureWidth <= 0)
	{
		OutError = TEXT("Layout data texture width must be greater than zero");
		return false;
	}

	for (const FRdcLayoutVaryingDesc& Varying : MaterialDesc.Layout.Varyings)
	{
		if (Varying.InputName.IsEmpty() ||
			Varying.AttributeName.IsEmpty() ||
			Varying.Components < 1 ||
			Varying.Components > 4 ||
			!IsSupportedVaryingType(Varying.ScalarType))
		{
			OutError = FString::Printf(
				TEXT("Invalid varying: input=%s attribute=%s type=%s components=%d"),
				*Varying.InputName,
				*Varying.AttributeName,
				*Varying.ScalarType,
				Varying.Components
			);
			return false;
		}
	}
	return true;
}


// 查找或创建 Master Material。
FRdcMasterMaterialOutcome FRdcMaterialBuilder::FindOrCreateMasterMaterial(
	const FRdcMaterialDesc& MaterialDesc,
	const TMap<FString, TWeakObjectPtr<UTexture2D>>& InputTextures
)
{
	FRdcMasterMaterialOutcome Outcome;
	if (!ValidateMaterialDesc(MaterialDesc, Outcome.Error))
	{
		return Outcome;
	}

	const FString ShaderKey = BuildShaderKey(MaterialDesc);
	if (const TWeakObjectPtr<UMaterial>* Cached = MasterCache.Find(ShaderKey))
	{
		if (Cached->IsValid())
		{
			Outcome.Material = Cached->Get();
			Outcome.Result = ERdcMaterialAssetResult::Reused;
			Outcome.AssetPath = Outcome.Material->GetPathName();
			return Outcome;
		}
	}

	const FString MaterialName = MakeMasterMaterialName(MaterialDesc);
	UMaterial* Material = LoadExistingMaster(MaterialName);
	const bool bCreated = Material == nullptr;
	if (bCreated)
	{
		Material = CreateMasterMaterial(
			MaterialDesc,
			InputTextures,
			MaterialName,
			Outcome.Error
		);
	}
	if (Material == nullptr)
	{
		return Outcome;
	}

	MasterCache.Add(ShaderKey, Material);
	Outcome.Material = Material;
	Outcome.Result = bCreated
		? ERdcMaterialAssetResult::Created
		: ERdcMaterialAssetResult::Reused;
	Outcome.AssetPath = Material->GetPathName();
	return Outcome;
}

// 查找或创建 Material Instance。
FRdcMaterialInstanceOutcome FRdcMaterialBuilder::FindOrCreateMaterialInstance(
	const FRdcMaterialDesc& MaterialDesc,
	UMaterial* ParentMaterial,
	const TMap<FString, TWeakObjectPtr<UTexture2D>>& InputTextures
)
{
	FRdcMaterialInstanceOutcome Outcome;
	if (ParentMaterial == nullptr)
	{
		Outcome.Error = TEXT("Material Instance parent is null");
		return Outcome;
	}

	if (const TWeakObjectPtr<UMaterialInstanceConstant>* Cached =
		InstanceCache.Find(MaterialDesc.EventId))
	{
		if (Cached->IsValid())
		{
			Outcome.Material = Cached->Get();
			Outcome.Result = ERdcMaterialAssetResult::Reused;
			Outcome.AssetPath = Outcome.Material->GetPathName();
			return Outcome;
		}
	}

	bool bNewAsset = false;
	UMaterialInstanceConstant* Instance = CreateOrUpdateMaterialInstance(
		MaterialDesc,
		ParentMaterial,
		InputTextures,
		MakeMaterialInstanceName(MaterialDesc.EventId),
		bNewAsset,
		Outcome.Error
	);
	if (Instance == nullptr)
	{
		return Outcome;
	}

	InstanceCache.Add(MaterialDesc.EventId, Instance);
	Outcome.Material = Instance;
	Outcome.Result = bNewAsset
		? ERdcMaterialAssetResult::Created
		: ERdcMaterialAssetResult::Reused;
	Outcome.AssetPath = Instance->GetPathName();
	return Outcome;
}

// ============================================================================
// 缓存键、资产名与资源加载
// ============================================================================

// 清空导入缓存。
void FRdcMaterialBuilder::ResetCache()
{
	MasterCache.Reset();
	InstanceCache.Reset();
}


// 生成 Master Material 的 shader 缓存键。
FString FRdcMaterialBuilder::BuildShaderKey(
	const FRdcMaterialDesc& MaterialDesc
) const
{
	FString Path = MaterialDesc.ShaderHlslPath;
	FPaths::NormalizeFilename(Path);
	Path.ToLowerInline();
	const FString VariantTag = RdcMaterialBuilderPrivate::MakeMaterialVariantTag(
		MaterialDesc
	);
	const bool bUsesOpacityMask = RdcMaterialBuilderPrivate::UsesOpacityMask(
		MaterialDesc
	);
	return FString::Printf(
		TEXT("%s|%08X|%s|%s|%s|%d"),
		*Path,
		RdcMaterialBuilderPrivate::ComputeFileCrc(MaterialDesc.ShaderHlslPath),
		*VariantTag,
		MaterialDesc.bConnectGraph ? TEXT("wired") : TEXT("unwired"),
		bUsesOpacityMask ? TEXT("masked") : TEXT("opaque"),
		MaterialDesc.bConnectGraph ? 0 : MaterialDesc.EventId
	);
}

// 生成 Master Material 资产名。
FString FRdcMaterialBuilder::MakeMasterMaterialName(
	const FRdcMaterialDesc& MaterialDesc
) const
{
	using namespace RdcMaterialBuilderPrivate;

	FString ShaderId = FPaths::GetCleanFilename(
		FPaths::GetPath(MaterialDesc.ShaderHlslPath)
	);
	ShaderId.RemoveFromStart(TEXT("ps_"), ESearchCase::IgnoreCase);
	if (ShaderId.IsEmpty())
	{
		ShaderId = TEXT("Unknown");
	}

	const FString VariantTag = MakeMaterialVariantTag(MaterialDesc);
	const bool bUsesOpacityMask = UsesOpacityMask(MaterialDesc);
	const bool bUseVariantName = IsMobileFinalColorMaterial(MaterialDesc);
	const FString ShaderCrcTag = FString::Printf(
		TEXT("_%08X"),
		ComputeFileCrc(MaterialDesc.ShaderHlslPath)
	);

	if (MaterialDesc.bConnectGraph)
	{
		return SanitizeAssetName(bUseVariantName
			? FString::Printf(
				TEXT("M_%s_%s%s%s"),
				*VariantTag,
				*ShaderId,
				*ShaderCrcTag,
				bUsesOpacityMask ? TEXT("_Masked") : TEXT("")
			)
			: FString::Printf(
				TEXT("M_%s%s%s"),
				*ShaderId,
				*ShaderCrcTag,
				bUsesOpacityMask ? TEXT("_Masked") : TEXT("")
			));
	}

	return SanitizeAssetName(bUseVariantName
		? FString::Printf(
			TEXT("M_%s_%s%s_Unwired_eid_%d"),
			*VariantTag,
			*ShaderId,
			*ShaderCrcTag,
			MaterialDesc.EventId
		)
		: FString::Printf(
			TEXT("M_%s%s_Unwired_eid_%d"),
			*ShaderId,
			*ShaderCrcTag,
			MaterialDesc.EventId
		));
}

// 生成 Material Instance 资产名。
FString FRdcMaterialBuilder::MakeMaterialInstanceName(int32 EventId) const
{
	return FString::Printf(TEXT("MI_eid_%d"), EventId);
}

// 加载已有 Master Material。
UMaterial* FRdcMaterialBuilder::LoadExistingMaster(
	const FString& MaterialName
) const
{
	return LoadObject<UMaterial>(
		nullptr,
		*RdcMaterialBuilderPrivate::MakeObjectPath(
			MasterAssetRootPath,
			MaterialName
		),
		nullptr,
		LOAD_NoWarn
	);
}

// 加载已有 Material Instance。
UMaterialInstanceConstant* FRdcMaterialBuilder::LoadExistingInstance(
	const FString& InstanceName
) const
{
	return LoadObject<UMaterialInstanceConstant>(
		nullptr,
		*RdcMaterialBuilderPrivate::MakeObjectPath(
			InstanceAssetRootPath,
			InstanceName
		),
		nullptr,
		LOAD_NoWarn
	);
}

// ============================================================================
// Master Material 节点图构建
// ============================================================================

// 创建主材质

// 创建 Master Material 和节点图。
UMaterial* FRdcMaterialBuilder::CreateMasterMaterial(
	const FRdcMaterialDesc& MaterialDesc,
	const TMap<FString, TWeakObjectPtr<UTexture2D>>& InputTextures,
	const FString& MaterialName,
	FString& OutError
) const
{
	using namespace RdcMaterialBuilderPrivate;

	FString ShaderCode;
	if (!FFileHelper::LoadFileToString(
		ShaderCode,
		*MaterialDesc.ShaderHlslPath
	) || ShaderCode.TrimStartAndEnd().IsEmpty())
	{
		OutError = TEXT("Failed to read Custom HLSL");
		return nullptr;
	}

	TArray<FTextureInput> TextureInputs;
	if (!CollectTextureInputs(
		MaterialDesc,
		InputTextures,
		MaterialDesc.bConnectGraph,
		TextureInputs,
		OutError
	))
	{
		return nullptr;
	}

	UPackage* Package = LoadOrCreatePackage(
		MakePackageName(MasterAssetRootPath, MaterialName)
	);
	if (Package == nullptr)
	{
		OutError = TEXT("Failed to create material package");
		return nullptr;
	}

	UMaterial* Material = NewObject<UMaterial>(
		Package,
		*MaterialName,
		RF_Public | RF_Standalone
	);
	if (Material == nullptr)
	{
		OutError = TEXT("Failed to allocate master material");
		return nullptr;
	}

#if WITH_EDITORONLY_DATA
	Material->EditorX = 900;
	Material->EditorY = 0;
#endif

	UMaterialExpressionCustom* Custom =
		NewObject<UMaterialExpressionCustom>(Material);
	if (Custom == nullptr)
	{
		OutError = TEXT("Failed to create Custom expression");
		return nullptr;
	}

	const bool bMobileFinalColor = IsMobileFinalColorMaterial(MaterialDesc);
	const bool bUsesOpacityMask = UsesOpacityMask(MaterialDesc);
	const bool bUsesFrontFace = MaterialDesc.Layout.SystemInputs.ContainsByPredicate(
		[](const FString& Value)
		{
			return Value.Equals(TEXT("FrontFace"), ESearchCase::IgnoreCase);
		}
	);

	if (bMobileFinalColor)
	{
		ShaderCode.ReplaceInline(TEXT("return out_Target0.rgb;"), TEXT("return out_Target0;"));
		ShaderCode.ReplaceInline(TEXT("return out_Target0.xyz;"), TEXT("return out_Target0;"));
	}

	Custom->Code = ShaderCode;
	Custom->OutputType = bMobileFinalColor ? CMOT_Float4 : CMOT_Float3;
	Custom->Description = MaterialDesc.bConnectGraph
		? bMobileFinalColor
			? TEXT("RenderDoc Mobile Final Color")
			: TEXT("RenderDoc Pixel Shader")
		: bMobileFinalColor
			? TEXT("RenderDoc Mobile Final Color (Unwired)")
			: TEXT("RenderDoc Pixel Shader (Unwired)");
	Custom->Desc = FPaths::GetCleanFilename(
		FPaths::GetPath(MaterialDesc.ShaderHlslPath)
	);

	if (!bMobileFinalColor)
	{
		// PC/GBuffer 路径需要额外输出 Normal、ORM Mask、OpacityMask。
		FCustomOutput NormalOutput;
		NormalOutput.OutputName = TEXT("Normal");
		NormalOutput.OutputType = CMOT_Float3;
		Custom->AdditionalOutputs.Add(NormalOutput);

		FCustomOutput MaskOutput;
		MaskOutput.OutputName = TEXT("Mask");
		MaskOutput.OutputType = CMOT_Float3;
		Custom->AdditionalOutputs.Add(MaskOutput);

		FCustomOutput OpacityOutput;
		OpacityOutput.OutputName = TEXT("OpacityMask");
		OpacityOutput.OutputType = CMOT_Float1;
		Custom->AdditionalOutputs.Add(OpacityOutput);
	}

	const int32 ExpectedOutputCount = bMobileFinalColor ? 1 : 4;
	if (BuildCustomOutputs(Custom) != ExpectedOutputCount)
	{
		OutError = TEXT("Failed to build Custom outputs");
		return nullptr;
	}
	AddExpression(Material, Custom, 0, 0);

	UE_LOG(
		LogRdcMaterialBuilder,
		Log,
		TEXT("[RDC2UE][Material] Create master. eid=%d platform=%s mode=%s graph=%s shading=%s textures=%d cb=%d buffers=%d varyings=%d masked=%d discard=%d"),
		MaterialDesc.EventId,
		*RdcPlatformToString(MaterialDesc.Layout.Platform),
		*RdcMaterialModeToString(MaterialDesc.Layout.MaterialMode),
		MaterialDesc.bConnectGraph ? TEXT("wired") : TEXT("unwired"),
		bMobileFinalColor ? TEXT("unlit_emissive") : TEXT("default_lit_gbuffer"),
		MaterialDesc.Layout.Textures.Num(),
		MaterialDesc.Layout.ConstantBufferSlots.Num(),
		MaterialDesc.Layout.Buffers.Num(),
		MaterialDesc.Layout.Varyings.Num(),
		MaterialDesc.bMasked ? 1 : 0,
		MaterialDesc.Layout.Flags.bUsesDiscard ? 1 : 0
	);

	// 创建 TextureObject 参数节点
	for (int32 Index = 0; Index < TextureInputs.Num(); ++Index)
	{
		const FTextureInput& Input = TextureInputs[Index];
		UMaterialExpressionTextureObjectParameter* TextureNode =
			NewObject<UMaterialExpressionTextureObjectParameter>(Material);
		if (TextureNode == nullptr)
		{
			OutError = FString::Printf(
				TEXT("Failed to create texture parameter: %s"),
				*Input.Name
			);
			return nullptr;
		}

		TextureNode->ParameterName = FName(*Input.Name);
		TextureNode->Texture = Input.Texture;
		TextureNode->SamplerType = Input.bSRGB
			? SAMPLERTYPE_Color
			: SAMPLERTYPE_LinearColor;
		TextureNode->Desc = Input.Name;
		AddExpression(Material, TextureNode, -900, Index * 180);
		if (MaterialDesc.bConnectGraph)
		{
			AddCustomInput(Custom, Input.Name, TextureNode);
		}
	}

	if (MaterialDesc.bConnectGraph)
	{
		FRdcVaryingPackingLayout Packing;
		if (!BuildRdcVaryingPacking(MaterialDesc.Layout, Packing, OutError))
		{
			return nullptr;
		}

		TArray<UMaterialExpressionTextureCoordinate*> TextureCoordinates;
		if (Packing.Varyings.Num() > 0)
		{
			for (int32 UVChannel = 0; UVChannel < Packing.UVChannelCount; ++UVChannel)
			{
				UMaterialExpressionTextureCoordinate* Coordinate =
					NewObject<UMaterialExpressionTextureCoordinate>(Material);
				if (Coordinate == nullptr)
				{
					OutError = TEXT("Failed to create packed varying UV expression");
					return nullptr;
				}
				Coordinate->CoordinateIndex = UVChannel;
				Coordinate->Desc = FString::Printf(TEXT("Packed Varyings UV%d"), UVChannel);
				AddExpression(
					Material,
					Coordinate,
					-900,
					TextureInputs.Num() * 180 + UVChannel * 100
				);
				TextureCoordinates.Add(Coordinate);
			}
		}

		// 超过 16 个 UV 标量时，溢出分量(scalar 16~19)改从 VertexColor 读取
		UMaterialExpressionVertexColor* VertexColor = nullptr;
		if (Packing.ColorScalarCount > 0)
		{
			VertexColor = NewObject<UMaterialExpressionVertexColor>(Material);
			if (VertexColor == nullptr)
			{
				OutError = TEXT("Failed to create packed varying vertex-color expression");
				return nullptr;
			}
			VertexColor->Desc = TEXT("Packed Varyings VertexColor");
			AddExpression(
				Material,
				VertexColor,
				-900,
				TextureInputs.Num() * 180 + Packing.UVChannelCount * 100
			);
		}

		for (int32 Index = 0; Index < Packing.Varyings.Num(); ++Index)
		{
			const FRdcPackedVaryingDesc& Packed = Packing.Varyings[Index];
			UMaterialExpression* VaryingExpression = BuildPackedVaryingExpression(
				Material,
				Packed,
				TextureCoordinates,
				VertexColor,
				TextureInputs.Num() * 180 + Index * 170,
				OutError
			);
			if (VaryingExpression == nullptr)
			{
				if (OutError.IsEmpty())
				{
					OutError = FString::Printf(
						TEXT("Failed to build packed varying: %s"),
						*Packed.InputName
					);
				}
				return nullptr;
			}
			AddCustomInput(Custom, Packed.InputName, VaryingExpression);
			UE_LOG(
				LogRdcMaterialBuilder,
				Log,
				TEXT("[RDC2UE][Material]   custom input %s <- %s components=%d scalarOffset=%d"),
				*Packed.InputName,
				*Packed.AttributeName,
				Packed.Components,
				Packed.ScalarOffset
			);
		}

		UMaterialExpressionTwoSidedSign* FrontFace = nullptr;
		UMaterialExpressionConstant* ZeroSystem = nullptr;
		for (const FString& SystemInput : MaterialDesc.Layout.SystemInputs)
		{
			UMaterialExpression* Source = nullptr;
			if (SystemInput.Equals(TEXT("FrontFace"), ESearchCase::IgnoreCase))
			{
				if (FrontFace == nullptr)
				{
					FrontFace = NewObject<UMaterialExpressionTwoSidedSign>(Material);
					if (FrontFace == nullptr)
					{
						OutError = TEXT("Failed to create TwoSidedSign expression");
						return nullptr;
					}
					AddExpression(Material, FrontFace, -520, TextureInputs.Num() * 180 + 260);
				}
				Source = FrontFace;
			}
			else
			{
				if (ZeroSystem == nullptr)
				{
					ZeroSystem = NewObject<UMaterialExpressionConstant>(Material);
					if (ZeroSystem == nullptr)
					{
						OutError = TEXT("Failed to create system input expression");
						return nullptr;
					}
					ZeroSystem->R = 0.0f;
					AddExpression(Material, ZeroSystem, -520, TextureInputs.Num() * 180 + 440);
				}
				Source = ZeroSystem;
			}
			AddCustomInput(Custom, SystemInput, Source);
		}

		if (bMobileFinalColor)
		{
			SetSingleShadingModel(Material, MSM_Unlit);
			Material->BlendMode = bUsesOpacityMask ? BLEND_Masked : BLEND_Opaque;
			Material->OpacityMaskClipValue = 0.1f;
			Material->bTangentSpaceNormal = false;
			Material->TwoSided = true;

			UMaterialExpressionComponentMask* MobileRGB = CreateOutputMask(
				Material,
				Custom,
				0,
				true,
				true,
				true,
				false,
				120
			);
			if (MobileRGB == nullptr)
			{
				OutError = TEXT("Failed to create mobile RGB mask");
				return nullptr;
			}
			Material->EmissiveColor.Connect(0, MobileRGB);

			if (bUsesOpacityMask)
			{
				UMaterialExpressionComponentMask* MobileAlpha = CreateOutputComponent(
					Material,
					Custom,
					0,
					3,
					200
				);
				if (MobileAlpha == nullptr)
				{
					OutError = TEXT("Failed to create mobile opacity alpha mask");
					return nullptr;
				}
				Material->OpacityMask.Connect(0, MobileAlpha);
			}

			UE_LOG(
				LogRdcMaterialBuilder,
				Log,
				TEXT("[RDC2UE][Material] Mobile output. eid=%d return->Emissive blend=%s alpha->mask=%d twoSided=%d"),
				MaterialDesc.EventId,
				bUsesOpacityMask ? TEXT("masked") : TEXT("opaque"),
				bUsesOpacityMask ? 1 : 0,
				Material->TwoSided ? 1 : 0
			);
		}
		else
		{
			UMaterialExpressionComponentMask* Metallic =
				CreateOutputComponent(Material, Custom, 2, 0, 120);
			UMaterialExpressionComponentMask* Specular =
				CreateOutputComponent(Material, Custom, 2, 1, 200);
			UMaterialExpressionComponentMask* Roughness =
				CreateOutputComponent(Material, Custom, 2, 2, 280);
			if (Metallic == nullptr || Specular == nullptr || Roughness == nullptr)
			{
				OutError = TEXT("Failed to create material output masks");
				return nullptr;
			}

			SetSingleShadingModel(Material, MSM_DefaultLit);
			Material->BaseColor.Connect(0, Custom);
			Material->Normal.Connect(1, Custom);
			Material->Metallic.Connect(0, Metallic);
			Material->Specular.Connect(0, Specular);
			Material->Roughness.Connect(0, Roughness);
			Material->OpacityMask.Connect(3, Custom);
			Material->BlendMode = bUsesOpacityMask ? BLEND_Masked : BLEND_Opaque;
			Material->OpacityMaskClipValue = 0.1f;
			Material->bTangentSpaceNormal = false;
			Material->TwoSided = bUsesOpacityMask || bUsesFrontFace;
		}
	}
	else
	{
		SetSingleShadingModel(
			Material,
			bMobileFinalColor ? MSM_Unlit : MSM_DefaultLit
		);
		Material->BlendMode = bUsesOpacityMask ? BLEND_Masked : BLEND_Opaque;
		Material->OpacityMaskClipValue = 0.1f;
		Material->bTangentSpaceNormal = false;
		Material->TwoSided = bMobileFinalColor ? true : bUsesOpacityMask;

		if (bUsesOpacityMask)
		{
			UMaterialExpressionConstant* OpacityMaskOne = NewObject<UMaterialExpressionConstant>(Material);
			if (OpacityMaskOne == nullptr)
			{
				OutError = TEXT("Failed to create opacity mask constant");
				return nullptr;
			}
			OpacityMaskOne->R = 1.0f;
			AddExpression(Material, OpacityMaskOne, 360, 180);
			Material->OpacityMask.Connect(0, OpacityMaskOne);
		}
	}

	Material->PostEditChange();
	FAssetRegistryModule::AssetCreated(Material);
	Material->MarkPackageDirty();
	Package->MarkPackageDirty();
	return Material;
}


// ============================================================================
// Material Instance 参数写入
// ============================================================================

// 创建或更新 Material Instance 参数。
UMaterialInstanceConstant* FRdcMaterialBuilder::CreateOrUpdateMaterialInstance(
	const FRdcMaterialDesc& MaterialDesc,
	UMaterial* ParentMaterial,
	const TMap<FString, TWeakObjectPtr<UTexture2D>>& InputTextures,
	const FString& InstanceName,
	bool& bOutNewAsset,
	FString& OutError
) const
{
	using namespace RdcMaterialBuilderPrivate;

	bOutNewAsset = false;
	TArray<FTextureInput> TextureInputs;
	if (!CollectTextureInputs(
		MaterialDesc,
		InputTextures,
		false,
		TextureInputs,
		OutError
	))
	{
		return nullptr;
	}

	UPackage* Package = LoadOrCreatePackage(
		MakePackageName(InstanceAssetRootPath, InstanceName)
	);
	if (Package == nullptr)
	{
		OutError = TEXT("Failed to create Material Instance package");
		return nullptr;
	}

	UMaterialInstanceConstant* Instance = LoadExistingInstance(InstanceName);
	if (Instance == nullptr)
	{
		Instance = NewObject<UMaterialInstanceConstant>(
			Package,
			*InstanceName,
			RF_Public | RF_Standalone
		);
		bOutNewAsset = Instance != nullptr;
	}
	else
	{
		Instance->Modify();
	}
	if (Instance == nullptr)
	{
		OutError = TEXT("Failed to allocate Material Instance");
		return nullptr;
	}

	Instance->SetParentEditorOnly(ParentMaterial);
	for (const FTextureInput& Input : TextureInputs)
	{
		if (Input.Texture != nullptr)
		{
			Instance->SetTextureParameterValueEditorOnly(
				FName(*Input.Name),
				Input.Texture
			);
		}
	}
	Instance->PostEditChange();
	Instance->MarkPackageDirty();
	Package->MarkPackageDirty();
	if (bOutNewAsset)
	{
		FAssetRegistryModule::AssetCreated(Instance);
	}
	return Instance;
}
