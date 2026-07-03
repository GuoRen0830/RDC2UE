// 解析 scene、mesh、material 和 shader layout 文件。
#include "RdcExportReader.h"

#include "Dom/JsonObject.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"

DEFINE_LOG_CATEGORY_STATIC(LogRdcExportReader, Fatal, All);


// ============================================================================
// JSON 与二进制读取工具
// ============================================================================

namespace RdcExportReaderPrivate
{
	// 读取并解析 JSON 对象。
	static bool LoadJsonObject(
		const FString& JsonPath,
		TSharedPtr<FJsonObject>& OutRootObject
	)
	{
		FString JsonText;
		if (!FFileHelper::LoadFileToString(JsonText, *JsonPath))
		{
			UE_LOG(
				LogRdcExportReader,
				Warning,
				TEXT("[RDC2UE][Reader] Failed to read json file: %s"),
				*JsonPath
			);
			return false;
		}

		TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(JsonText);
		if (!FJsonSerializer::Deserialize(Reader, OutRootObject) || !OutRootObject.IsValid())
		{
			UE_LOG(
				LogRdcExportReader,
				Warning,
				TEXT("[RDC2UE][Reader] Failed to parse json file: %s"),
				*JsonPath
			);
			return false;
		}

		return true;
	}

	// 解析相对路径为绝对路径
	// 把相对路径解析到 JSON 文件所在目录。
	static FString ResolvePathRelativeToFile(
		const FString& OwnerJsonPath,
		const FString& ReferencedPath
	)
	{
		FString Result = ReferencedPath;
		if (FPaths::IsRelative(Result))
		{
			Result = FPaths::Combine(FPaths::GetPath(OwnerJsonPath), Result);
		}

		FPaths::NormalizeFilename(Result);
		FPaths::CollapseRelativeDirectories(Result);
		return Result;
	}

	// 尝试读取 JSON 整数字段。
	static bool TryGetIntField(
		const TSharedPtr<FJsonObject>& Object,
		const FString& FieldName,
		int32& OutValue
	)
	{
		double Number = 0.0;
		if (!Object.IsValid() || !Object->TryGetNumberField(FieldName, Number))
		{
			return false;
		}

		OutValue = static_cast<int32>(Number);
		return true;
	}

	// 解析带槽位编号的参数名。
	static bool ParseIndexedName(
		const FString& Name,
		const FString& Prefix,
		const FString& Suffix,
		int32& OutSlot
	)
	{
		if (!Name.StartsWith(Prefix, ESearchCase::IgnoreCase))
		{
			return false;
		}

		FString NumberText = Name.Mid(Prefix.Len());
		if (!Suffix.IsEmpty())
		{
			if (!NumberText.EndsWith(Suffix, ESearchCase::IgnoreCase))
			{
				return false;
			}
			NumberText.LeftChopInline(Suffix.Len(), false);
		}

		if (NumberText.IsEmpty() || !NumberText.IsNumeric())
		{
			return false;
		}

		OutSlot = FCString::Atoi(*NumberText);
		return true;
	}

	// 读取 JSON 字符串数组。
	static bool ReadStringArray(
		const TSharedPtr<FJsonObject>& Object,
		const FString& FieldName,
		TArray<FString>& OutValues
	)
	{
		OutValues.Reset();

		const TArray<TSharedPtr<FJsonValue>>* Values = nullptr;
		if (!Object.IsValid() || !Object->TryGetArrayField(FieldName, Values))
		{
			return false;
		}

		for (const TSharedPtr<FJsonValue>& Value : *Values)
		{
			if (!Value.IsValid() || Value->Type != EJson::String)
			{
				return false;
			}
			OutValues.Add(Value->AsString());
		}

		return true;
	}


	// 检查标量类型是否支持打包。
	static bool IsSupportedScalarType(const FString& ScalarType)
	{
		return
			ScalarType.Equals(TEXT("float"), ESearchCase::IgnoreCase) ||
			ScalarType.Equals(TEXT("int"), ESearchCase::IgnoreCase) ||
			ScalarType.Equals(TEXT("uint"), ESearchCase::IgnoreCase);
	}

	// 判断是否为标准 mesh 属性。
	static bool IsStandardMeshAttribute(const FString& AttributeName)
	{
		return
			AttributeName == TEXT("POSITION") ||
			AttributeName == TEXT("TANGENT") ||
			AttributeName == TEXT("BINORMAL_SIGN") ||
			AttributeName == TEXT("NORMAL") ||
			AttributeName == TEXT("TEXCOORD_0");
	}

	// 判断属性是否为浮点数据。
	static bool IsFloatAttribute(
		const FRdcAttributeDesc* Attribute,
		int32 Components
	)
	{
		return Attribute != nullptr &&
			Attribute->ComponentCount == Components &&
			Attribute->ScalarType.Equals(TEXT("float"), ESearchCase::IgnoreCase);
	}

	// 检查属性数据范围是否有效。
	static bool ValidateAttributeRange(
		const FRdcAttributeDesc& Attribute,
		int32 VertexCount,
		int64 BinarySize
	)
	{
		if (Attribute.ComponentCount <= 0 || Attribute.ComponentCount > 4 ||
			Attribute.ByteOffset < 0 || VertexCount <= 0 ||
			!IsSupportedScalarType(Attribute.ScalarType))
		{
			return false;
		}

		const int64 ByteCount =
			static_cast<int64>(VertexCount) *
			static_cast<int64>(Attribute.ComponentCount) * 4;
		const int64 EndOffset = static_cast<int64>(Attribute.ByteOffset) + ByteCount;
		return EndOffset >= 0 && EndOffset <= BinarySize;
	}

	// 从二进制 mesh 数据读取一个字。
	static uint32 ReadWord(const TArray<uint8>& Bytes, int64 ByteOffset)
	{
		uint32 Value = 0;
		FMemory::Memcpy(&Value, Bytes.GetData() + ByteOffset, sizeof(uint32));
		return Value;
	}

	// 从二进制 mesh 数据读取一个浮点数。
	static float ReadFloat(const TArray<uint8>& Bytes, int64 ByteOffset)
	{
		const uint32 RawValue = ReadWord(Bytes, ByteOffset);
		float Value = 0.0f;
		FMemory::Memcpy(&Value, &RawValue, sizeof(float));
		return Value;
	}

	// 按槽位和索引稳定排序 layout 数据。
	static void SortLayout(FRdcShaderLayoutDesc& Layout)
	{
		Layout.ConstantBufferSlots.Sort();
		Layout.Buffers.Sort([](const FRdcLayoutBufferDesc& A, const FRdcLayoutBufferDesc& B)
		{
			return A.Slot < B.Slot;
		});
		Layout.Textures.Sort([](const FRdcLayoutTextureDesc& A, const FRdcLayoutTextureDesc& B)
		{
			return A.Slot < B.Slot;
		});
		Layout.Samplers.Sort([](const FRdcLayoutSamplerUseDesc& A, const FRdcLayoutSamplerUseDesc& B)
		{
			if (A.TextureSlot != B.TextureSlot)
			{
				return A.TextureSlot < B.TextureSlot;
			}
			return A.SamplerSlot < B.SamplerSlot;
		});
	}
}

// ============================================================================
// scene.json
// ============================================================================

// scene.json


// 读取导出的 scene.json。
bool FRdcExportReader::ReadSceneJson(
	const FString& ScenePath,
	FRdcSceneDesc& OutSceneDesc
)
{
	using namespace RdcExportReaderPrivate;

	OutSceneDesc = FRdcSceneDesc();

	TSharedPtr<FJsonObject> RootObject;
	if (!LoadJsonObject(ScenePath, RootObject))
	{
		return false;
	}

	OutSceneDesc.ScenePath = ScenePath;
	OutSceneDesc.SceneDir = FPaths::GetPath(ScenePath);
	FPaths::NormalizeFilename(OutSceneDesc.ScenePath);
	FPaths::NormalizeFilename(OutSceneDesc.SceneDir);

	FString PlatformText;
	if (RootObject->TryGetStringField(TEXT("platform"), PlatformText))
	{
		OutSceneDesc.Platform = RdcParsePlatform(PlatformText);
	}

	const TArray<TSharedPtr<FJsonValue>>* DrawValues = nullptr;
	if (!RootObject->TryGetArrayField(TEXT("draws"), DrawValues))
	{
		UE_LOG(
			LogRdcExportReader,
			Warning,
			TEXT("[RDC2UE][Reader] scene.json does not contain a draws array: %s"),
			*ScenePath
		);
		return false;
	}

	for (int32 DrawIndex = 0; DrawIndex < DrawValues->Num(); ++DrawIndex)
	{
		const TSharedPtr<FJsonValue>& DrawValue = (*DrawValues)[DrawIndex];
		if (!DrawValue.IsValid() || DrawValue->Type != EJson::Object)
		{
			UE_LOG(
				LogRdcExportReader,
				Warning,
				TEXT("[RDC2UE][Reader] Draw %d is not an object"),
				DrawIndex
			);
			continue;
		}

		const TSharedPtr<FJsonObject> DrawObject = DrawValue->AsObject();
		int32 EventId = 0;
		FString MeshPath;
		FString MaterialPath;

		if (!TryGetIntField(DrawObject, TEXT("eid"), EventId) ||
			!DrawObject->TryGetStringField(TEXT("mesh"), MeshPath))
		{
			UE_LOG(
				LogRdcExportReader,
				Warning,
				TEXT("[RDC2UE][Reader] Draw %d is missing eid/mesh"),
				DrawIndex
			);
			continue;
		}

		FRdcDrawDesc DrawDesc;
		DrawDesc.EventId = EventId;
		DrawDesc.MeshJsonPath = ResolvePathRelativeToFile(ScenePath, MeshPath);
		if (DrawObject->TryGetStringField(TEXT("material"), MaterialPath) &&
			!MaterialPath.IsEmpty())
		{
			DrawDesc.MaterialJsonPath = ResolvePathRelativeToFile(ScenePath, MaterialPath);
		}
		OutSceneDesc.Draws.Add(DrawDesc);
	}

	UE_LOG(
		LogRdcExportReader,
		Log,
		TEXT("[RDC2UE][Reader] scene platform=%s draws=%d path=%s"),
		*RdcPlatformToString(OutSceneDesc.Platform),
		OutSceneDesc.Draws.Num(),
		*ScenePath
	);

	return true;
}

// ============================================================================
// mesh_eid_xxx.json
// ============================================================================

// mesh_eid_xxx.json


// 读取单个 mesh 的 JSON 描述。
bool FRdcExportReader::ReadMeshJson(
	const FString& MeshJsonPath,
	int32 EventId,
	FRdcMeshDesc& OutMeshDesc
)
{
	using namespace RdcExportReaderPrivate;

	OutMeshDesc = FRdcMeshDesc();
	OutMeshDesc.EventId = EventId;
	OutMeshDesc.MeshJsonPath = MeshJsonPath;
	FPaths::NormalizeFilename(OutMeshDesc.MeshJsonPath);

	TSharedPtr<FJsonObject> RootObject;
	if (!LoadJsonObject(MeshJsonPath, RootObject))
	{
		return false;
	}

	FString BufferPath;
	if (!RootObject->TryGetStringField(TEXT("buffer"), BufferPath) ||
		!TryGetIntField(RootObject, TEXT("vertices"), OutMeshDesc.VertexCount))
	{
		UE_LOG(
			LogRdcExportReader,
			Warning,
			TEXT("[RDC2UE][Reader] Mesh is missing buffer/vertices: %s"),
			*MeshJsonPath
		);
		return false;
	}

	OutMeshDesc.BinPath = ResolvePathRelativeToFile(MeshJsonPath, BufferPath);

	// instances 为可选字段，旧导出缺省按单实例处理。
	TryGetIntField(RootObject, TEXT("instances"), OutMeshDesc.InstanceCount);
	if (OutMeshDesc.InstanceCount < 1)
	{
		OutMeshDesc.InstanceCount = 1;
	}

	const TSharedPtr<FJsonObject>* AttributesObject = nullptr;
	if (!RootObject->TryGetObjectField(TEXT("attributes"), AttributesObject) ||
		AttributesObject == nullptr || !AttributesObject->IsValid())
	{
		UE_LOG(
			LogRdcExportReader,
			Warning,
			TEXT("[RDC2UE][Reader] Mesh does not contain an attributes object: %s"),
			*MeshJsonPath
		);
		return false;
	}

	for (const TPair<FString, TSharedPtr<FJsonValue>>& Pair : (*AttributesObject)->Values)
	{
		if (!Pair.Value.IsValid() || Pair.Value->Type != EJson::Object)
		{
			UE_LOG(
				LogRdcExportReader,
				Warning,
				TEXT("[RDC2UE][Reader] Attribute %s is not an object: %s"),
				*Pair.Key,
				*MeshJsonPath
			);
			return false;
		}

		const TSharedPtr<FJsonObject> AttributeObject = Pair.Value->AsObject();
		FRdcAttributeDesc AttributeDesc;
		// type 缺省为 float（标准属性恒 float，仅动态 varying 才写 int/uint）。
		if (!TryGetIntField(AttributeObject, TEXT("components"), AttributeDesc.ComponentCount) ||
			!TryGetIntField(AttributeObject, TEXT("offset"), AttributeDesc.ByteOffset))
		{
			UE_LOG(
				LogRdcExportReader,
				Warning,
				TEXT("[RDC2UE][Reader] Attribute %s is missing components/offset: %s"),
				*Pair.Key,
				*MeshJsonPath
			);
			return false;
		}
		if (!AttributeObject->TryGetStringField(TEXT("type"), AttributeDesc.ScalarType))
		{
			AttributeDesc.ScalarType = TEXT("float");
		}

		AttributeDesc.Count = OutMeshDesc.VertexCount;
		OutMeshDesc.Attributes.Add(Pair.Key, AttributeDesc);
	}

	return true;
}


// ============================================================================
// mesh_eid_xxx.bin
// ============================================================================

// mesh_eid_xxx.bin

// 读取单个 mesh 的二进制顶点数据。
bool FRdcExportReader::ReadMeshBin(
	const FRdcMeshDesc& MeshDesc,
	FRdcMeshData& OutMeshData
)
{
	using namespace RdcExportReaderPrivate;

	OutMeshData = FRdcMeshData();

	TArray<uint8> Binary;
	if (!FFileHelper::LoadFileToArray(Binary, *MeshDesc.BinPath))
	{
		UE_LOG(
			LogRdcExportReader,
			Warning,
			TEXT("[RDC2UE][Reader] Failed to read mesh binary: %s"),
			*MeshDesc.BinPath
		);
		return false;
	}

	const FRdcAttributeDesc* Position = MeshDesc.Attributes.Find(TEXT("POSITION"));
	const FRdcAttributeDesc* Tangent = MeshDesc.Attributes.Find(TEXT("TANGENT"));
	const FRdcAttributeDesc* BinormalSign = MeshDesc.Attributes.Find(TEXT("BINORMAL_SIGN"));
	const FRdcAttributeDesc* Normal = MeshDesc.Attributes.Find(TEXT("NORMAL"));
	const FRdcAttributeDesc* UV0 = MeshDesc.Attributes.Find(TEXT("TEXCOORD_0"));

	// POSITION 是两端共同的硬要求；其它标准属性 mobile 可缺省。
	if (!IsFloatAttribute(Position, 3))
	{
		UE_LOG(
			LogRdcExportReader,
			Warning,
			TEXT("[RDC2UE][Reader] POSITION is missing or mismatched. eid=%d platform=%s"),
			MeshDesc.EventId,
			*RdcPlatformToString(MeshDesc.Platform)
		);
		return false;
	}

	const bool bHasTangent = IsFloatAttribute(Tangent, 3);
	const bool bHasBinormalSign = IsFloatAttribute(BinormalSign, 1);
	const bool bHasNormal = IsFloatAttribute(Normal, 3);
	const bool bHasUV0 = IsFloatAttribute(UV0, 2);
	const bool bHasFullStandardAttributes =
		bHasTangent && bHasBinormalSign && bHasNormal && bHasUV0;

	if (!bHasFullStandardAttributes && MeshDesc.Platform != ERdcPlatform::Mobile)
	{
		UE_LOG(
			LogRdcExportReader,
			Warning,
			TEXT("[RDC2UE][Reader] Standard attributes are missing or mismatched. eid=%d platform=%s tangent=%d binormal=%d normal=%d uv0=%d"),
			MeshDesc.EventId,
			*RdcPlatformToString(MeshDesc.Platform),
			bHasTangent ? 1 : 0,
			bHasBinormalSign ? 1 : 0,
			bHasNormal ? 1 : 0,
			bHasUV0 ? 1 : 0
		);
		return false;
	}

	if (!bHasFullStandardAttributes)
	{
		UE_LOG(
			LogRdcExportReader,
			Log,
			TEXT("[RDC2UE][Reader] Mobile mesh uses default attributes. eid=%d tangent=%d binormal=%d normal=%d uv0=%d"),
			MeshDesc.EventId,
			bHasTangent ? 1 : 0,
			bHasBinormalSign ? 1 : 0,
			bHasNormal ? 1 : 0,
			bHasUV0 ? 1 : 0
		);
	}

	for (const TPair<FString, FRdcAttributeDesc>& Pair : MeshDesc.Attributes)
	{
		if (!ValidateAttributeRange(Pair.Value, MeshDesc.VertexCount, Binary.Num()))
		{
			UE_LOG(
				LogRdcExportReader,
				Warning,
				TEXT("[RDC2UE][Reader] Invalid attribute range. eid=%d attribute=%s"),
				MeshDesc.EventId,
				*Pair.Key
			);
			return false;
		}
	}

	OutMeshData.Positions.Reserve(MeshDesc.VertexCount);
	OutMeshData.Tangents.Reserve(MeshDesc.VertexCount);
	OutMeshData.BinormalSigns.Reserve(MeshDesc.VertexCount);
	OutMeshData.Normals.Reserve(MeshDesc.VertexCount);
	OutMeshData.UV0.Reserve(MeshDesc.VertexCount);

	for (int32 VertexIndex = 0; VertexIndex < MeshDesc.VertexCount; ++VertexIndex)
	{
		const int64 PositionBase =
			static_cast<int64>(Position->ByteOffset) + static_cast<int64>(VertexIndex) * 12;

		OutMeshData.Positions.Add(FVector(
			ReadFloat(Binary, PositionBase + 0),
			ReadFloat(Binary, PositionBase + 4),
			ReadFloat(Binary, PositionBase + 8)
		));

		if (bHasTangent)
		{
			const int64 TangentBase =
				static_cast<int64>(Tangent->ByteOffset) + static_cast<int64>(VertexIndex) * 12;
			OutMeshData.Tangents.Add(FVector(
				ReadFloat(Binary, TangentBase + 0),
				ReadFloat(Binary, TangentBase + 4),
				ReadFloat(Binary, TangentBase + 8)
			));
		}
		else
		{
			OutMeshData.Tangents.Add(FVector(1.0f, 0.0f, 0.0f));
		}

		if (bHasBinormalSign)
		{
			const int64 SignBase =
				static_cast<int64>(BinormalSign->ByteOffset) + static_cast<int64>(VertexIndex) * 4;
			OutMeshData.BinormalSigns.Add(ReadFloat(Binary, SignBase));
		}
		else
		{
			OutMeshData.BinormalSigns.Add(1.0f);
		}

		if (bHasNormal)
		{
			const int64 NormalBase =
				static_cast<int64>(Normal->ByteOffset) + static_cast<int64>(VertexIndex) * 12;
			OutMeshData.Normals.Add(FVector(
				ReadFloat(Binary, NormalBase + 0),
				ReadFloat(Binary, NormalBase + 4),
				ReadFloat(Binary, NormalBase + 8)
			));
		}
		else
		{
			OutMeshData.Normals.Add(FVector(0.0f, 0.0f, 1.0f));
		}

		if (bHasUV0)
		{
			const int64 UVBase =
				static_cast<int64>(UV0->ByteOffset) + static_cast<int64>(VertexIndex) * 8;
			OutMeshData.UV0.Add(FVector2D(
				ReadFloat(Binary, UVBase + 0),
				ReadFloat(Binary, UVBase + 4)
			));
		}
		else
		{
			OutMeshData.UV0.Add(FVector2D::ZeroVector);
		}
	}

	for (const TPair<FString, FRdcAttributeDesc>& Pair : MeshDesc.Attributes)
	{
		if (IsStandardMeshAttribute(Pair.Key))
		{
			continue;
		}

		const FRdcAttributeDesc& Attribute = Pair.Value;
		const int64 ScalarCount64 =
			static_cast<int64>(MeshDesc.VertexCount) * Attribute.ComponentCount;
		if (ScalarCount64 > MAX_int32)
		{
			UE_LOG(
				LogRdcExportReader,
				Warning,
				TEXT("[RDC2UE][Reader] Dynamic attribute is too large. eid=%d attribute=%s"),
				MeshDesc.EventId,
				*Pair.Key
			);
			return false;
		}

		FRdcRawAttributeData AttributeData;
		AttributeData.ComponentCount = Attribute.ComponentCount;
		AttributeData.ScalarType = Attribute.ScalarType;
		AttributeData.RawValues.SetNumUninitialized(static_cast<int32>(ScalarCount64));

		for (int32 ScalarIndex = 0; ScalarIndex < AttributeData.RawValues.Num(); ++ScalarIndex)
		{
			const int64 ByteOffset =
				static_cast<int64>(Attribute.ByteOffset) + static_cast<int64>(ScalarIndex) * 4;
			AttributeData.RawValues[ScalarIndex] = ReadWord(Binary, ByteOffset);
		}

		OutMeshData.DynamicAttributes.Add(Pair.Key, MoveTemp(AttributeData));
	}

	UE_LOG(
		LogRdcExportReader,
		Log,
		TEXT("[RDC2UE][Reader] mesh eid=%d platform=%s vertices=%d instances=%d attrs=%d dynamic=%d"),
		MeshDesc.EventId,
		*RdcPlatformToString(MeshDesc.Platform),
		MeshDesc.VertexCount,
		MeshDesc.InstanceCount,
		MeshDesc.Attributes.Num(),
		OutMeshData.DynamicAttributes.Num()
	);

	return true;
}

// ============================================================================
// ue_custom_layout.json
// ============================================================================

// ue_custom_layout.json


// 读取 converter 生成的 layout JSON。
bool FRdcExportReader::ReadShaderLayoutJson(
	const FString& LayoutJsonPath,
	FRdcShaderLayoutDesc& OutLayoutDesc
)
{
	using namespace RdcExportReaderPrivate;

	OutLayoutDesc = FRdcShaderLayoutDesc();

	TSharedPtr<FJsonObject> RootObject;
	if (!LoadJsonObject(LayoutJsonPath, RootObject))
	{
		return false;
	}

	if (!TryGetIntField(RootObject, TEXT("width"), OutLayoutDesc.DataTextureWidth))
	{
		UE_LOG(
			LogRdcExportReader,
			Warning,
			TEXT("[RDC2UE][Reader] Layout is missing width: %s"),
			*LayoutJsonPath
		);
		return false;
	}

	FString PlatformText;
	if (RootObject->TryGetStringField(TEXT("platform"), PlatformText))
	{
		OutLayoutDesc.Platform = RdcParsePlatform(PlatformText);
	}

	RootObject->TryGetStringField(TEXT("shaderFormat"), OutLayoutDesc.ShaderFormat);

	FString MaterialModeText;
	if (RootObject->TryGetStringField(TEXT("materialMode"), MaterialModeText))
	{
		OutLayoutDesc.MaterialMode = RdcParseMaterialMode(MaterialModeText);
	}

	const TSharedPtr<FJsonObject>* FlagsObject = nullptr;
	if (RootObject->TryGetObjectField(TEXT("flags"), FlagsObject) &&
		FlagsObject != nullptr && FlagsObject->IsValid())
	{
		(*FlagsObject)->TryGetBoolField(
			TEXT("usesDiscard"),
			OutLayoutDesc.Flags.bUsesDiscard
		);
	}

	const TArray<TSharedPtr<FJsonValue>>* Values = nullptr;

	if (RootObject->TryGetArrayField(TEXT("cb"), Values))
	{
		for (const TSharedPtr<FJsonValue>& Value : *Values)
		{
			if (!Value.IsValid() || Value->Type != EJson::Number)
			{
				return false;
			}
			OutLayoutDesc.ConstantBufferSlots.Add(static_cast<int32>(Value->AsNumber()));
		}
	}

	if (RootObject->TryGetArrayField(TEXT("buffers"), Values))
	{
		for (const TSharedPtr<FJsonValue>& Value : *Values)
		{
			if (!Value.IsValid() || Value->Type != EJson::Object)
			{
				return false;
			}

			const TSharedPtr<FJsonObject> BufferObject = Value->AsObject();
			FRdcLayoutBufferDesc BufferDesc;
			if (!TryGetIntField(BufferObject, TEXT("slot"), BufferDesc.Slot) ||
				!BufferObject->TryGetStringField(TEXT("type"), BufferDesc.ResourceType))
			{
				return false;
			}

			BufferDesc.bHasStride = TryGetIntField(BufferObject, TEXT("stride"), BufferDesc.Stride);
			OutLayoutDesc.Buffers.Add(BufferDesc);
		}
	}

	// Textures
	if (RootObject->TryGetArrayField(TEXT("textures"), Values))
	{
		for (const TSharedPtr<FJsonValue>& Value : *Values)
		{
			if (!Value.IsValid() || Value->Type != EJson::Object)
			{
				return false;
			}

			const TSharedPtr<FJsonObject> TextureObject = Value->AsObject();
			FRdcLayoutTextureDesc TextureDesc;
			if (!TryGetIntField(TextureObject, TEXT("slot"), TextureDesc.Slot) ||
				!TextureObject->TryGetBoolField(TEXT("data"), TextureDesc.bIsDataTexture))
			{
				return false;
			}
			OutLayoutDesc.Textures.Add(TextureDesc);
		}
	}

	if (RootObject->TryGetArrayField(TEXT("samplers"), Values))
	{
		for (const TSharedPtr<FJsonValue>& Value : *Values)
		{
			if (!Value.IsValid() || Value->Type != EJson::Object)
			{
				return false;
			}

			const TSharedPtr<FJsonObject> SamplerObject = Value->AsObject();
			FRdcLayoutSamplerUseDesc SamplerDesc;
			if (!TryGetIntField(SamplerObject, TEXT("texture"), SamplerDesc.TextureSlot) ||
				!TryGetIntField(SamplerObject, TEXT("sampler"), SamplerDesc.SamplerSlot) ||
				!TryGetIntField(SamplerObject, TEXT("owner"), SamplerDesc.OwnerSlot))
			{
				return false;
			}
			OutLayoutDesc.Samplers.Add(SamplerDesc);
		}
	}

	if (RootObject->TryGetArrayField(TEXT("varyings"), Values))
	{
		for (const TSharedPtr<FJsonValue>& Value : *Values)
		{
			if (!Value.IsValid() || Value->Type != EJson::Object)
			{
				return false;
			}

			const TSharedPtr<FJsonObject> VaryingObject = Value->AsObject();
			FRdcLayoutVaryingDesc VaryingDesc;
			if (!VaryingObject->TryGetStringField(TEXT("input"), VaryingDesc.InputName) ||
				!VaryingObject->TryGetStringField(TEXT("attribute"), VaryingDesc.AttributeName) ||
				!VaryingObject->TryGetStringField(TEXT("type"), VaryingDesc.ScalarType) ||
				!TryGetIntField(VaryingObject, TEXT("components"), VaryingDesc.Components))
			{
				return false;
			}

			OutLayoutDesc.Varyings.Add(VaryingDesc);
		}
	}

	// 兼容旧字段 system 和新字段 systems。
	if (RootObject->TryGetArrayField(TEXT("system"), Values) ||
		RootObject->TryGetArrayField(TEXT("systems"), Values))
	{
		for (const TSharedPtr<FJsonValue>& Value : *Values)
		{
			if (!Value.IsValid() || Value->Type != EJson::String)
			{
				return false;
			}
			OutLayoutDesc.SystemInputs.Add(Value->AsString());
		}
	}

	SortLayout(OutLayoutDesc);
	UE_LOG(
		LogRdcExportReader,
		Log,
		TEXT("[RDC2UE][Reader] layout platform=%s shaderFormat=%s mode=%s cb=%d textures=%d buffers=%d varyings=%d systems=%d discard=%d path=%s"),
		*RdcPlatformToString(OutLayoutDesc.Platform),
		OutLayoutDesc.ShaderFormat.IsEmpty() ? TEXT("unknown") : *OutLayoutDesc.ShaderFormat,
		*RdcMaterialModeToString(OutLayoutDesc.MaterialMode),
		OutLayoutDesc.ConstantBufferSlots.Num(),
		OutLayoutDesc.Textures.Num(),
		OutLayoutDesc.Buffers.Num(),
		OutLayoutDesc.Varyings.Num(),
		OutLayoutDesc.SystemInputs.Num(),
		OutLayoutDesc.Flags.bUsesDiscard ? 1 : 0,
		*LayoutJsonPath
	);
	return true;
}

// ============================================================================
// mat_eid_xxx.json
// ============================================================================

// mat_eid_xxx.json


// 读取单个材质描述 JSON。
bool FRdcExportReader::ReadMaterialJson(
	const FString& MaterialJsonPath,
	int32 EventId,
	FRdcMaterialDesc& OutMaterialDesc
)
{
	using namespace RdcExportReaderPrivate;

	OutMaterialDesc = FRdcMaterialDesc();
	OutMaterialDesc.EventId = EventId;
	OutMaterialDesc.MaterialJsonPath = MaterialJsonPath;
	FPaths::NormalizeFilename(OutMaterialDesc.MaterialJsonPath);

	TSharedPtr<FJsonObject> RootObject;
	if (!LoadJsonObject(MaterialJsonPath, RootObject))
	{
		return false;
	}

	FString MeshPath;
	FString ShaderPath;
	FString LayoutPath;
	if (!RootObject->TryGetStringField(TEXT("mesh"), MeshPath) ||
		!RootObject->TryGetStringField(TEXT("shader"), ShaderPath) ||
		!RootObject->TryGetStringField(TEXT("layout"), LayoutPath))
	{
		UE_LOG(
			LogRdcExportReader,
			Warning,
			TEXT("[RDC2UE][Reader] Material is missing mesh/shader/layout: %s"),
			*MaterialJsonPath
		);
		return false;
	}

	OutMaterialDesc.MeshJsonPath = ResolvePathRelativeToFile(MaterialJsonPath, MeshPath);
	OutMaterialDesc.ShaderHlslPath = ResolvePathRelativeToFile(MaterialJsonPath, ShaderPath);
	OutMaterialDesc.LayoutJsonPath = ResolvePathRelativeToFile(MaterialJsonPath, LayoutPath);

	OutMaterialDesc.bMasked = false;
	RootObject->TryGetBoolField(TEXT("masked"), OutMaterialDesc.bMasked);

	const TSharedPtr<FJsonObject>* ConstantBuffersObject = nullptr;
	if (RootObject->TryGetObjectField(TEXT("cb"), ConstantBuffersObject) &&
		ConstantBuffersObject != nullptr && ConstantBuffersObject->IsValid())
	{
		for (const TPair<FString, TSharedPtr<FJsonValue>>& Pair : (*ConstantBuffersObject)->Values)
		{
			if (!Pair.Value.IsValid() || Pair.Value->Type != EJson::String)
			{
				return false;
			}

			FRdcConstantBufferDesc Desc;
			if (!ParseIndexedName(Pair.Key, TEXT("b"), TEXT(""), Desc.Slot))
			{
				return false;
			}
			Desc.AbsDataPath = ResolvePathRelativeToFile(
				MaterialJsonPath,
				Pair.Value->AsString()
			);
			OutMaterialDesc.ConstantBuffers.Add(Desc);
		}
	}

	const TSharedPtr<FJsonObject>* BuffersObject = nullptr;
	if (RootObject->TryGetObjectField(TEXT("buffers"), BuffersObject) &&
		BuffersObject != nullptr && BuffersObject->IsValid())
	{
		for (const TPair<FString, TSharedPtr<FJsonValue>>& Pair : (*BuffersObject)->Values)
		{
			if (!Pair.Value.IsValid() || Pair.Value->Type != EJson::String)
			{
				return false;
			}

			FRdcBufferDataDesc Desc;
			Desc.ParameterName = Pair.Key;
			if (!ParseIndexedName(Pair.Key, TEXT("T"), TEXT("Data"), Desc.Slot))
			{
				return false;
			}
			Desc.AbsDataPath = ResolvePathRelativeToFile(
				MaterialJsonPath,
				Pair.Value->AsString()
			);
			OutMaterialDesc.Buffers.Add(Desc);
		}
	}

    // Textures
	const TSharedPtr<FJsonObject>* TexturesObject = nullptr;
	if (RootObject->TryGetObjectField(TEXT("textures"), TexturesObject) &&
		TexturesObject != nullptr && TexturesObject->IsValid())
	{
		for (const TPair<FString, TSharedPtr<FJsonValue>>& Pair : (*TexturesObject)->Values)
		{
			if (!Pair.Value.IsValid() || Pair.Value->Type != EJson::Object)
			{
				return false;
			}

			const TSharedPtr<FJsonObject> TextureObject = Pair.Value->AsObject();
			FRdcTextureSlotDesc Desc;
			Desc.ParameterName = Pair.Key;

			FString TexturePath;
			if (!ParseIndexedName(Pair.Key, TEXT("T"), TEXT(""), Desc.Slot) ||
				!TextureObject->TryGetStringField(TEXT("file"), TexturePath) ||
				!TextureObject->TryGetBoolField(TEXT("srgb"), Desc.bSRGB))
			{
				return false;
			}
			Desc.AbsTexturePath = ResolvePathRelativeToFile(
				MaterialJsonPath,
				TexturePath
			);
			TextureObject->TryGetBoolField(TEXT("noMipmaps"), Desc.bNoMipmaps);

			const TSharedPtr<FJsonObject>* SamplerObject = nullptr;
			if (TextureObject->TryGetObjectField(TEXT("sampler"), SamplerObject) &&
				SamplerObject != nullptr && SamplerObject->IsValid())
			{
				Desc.bHasSampler = true;
				if (!ReadStringArray(*SamplerObject, TEXT("filter"), Desc.Sampler.Filter) ||
					!ReadStringArray(*SamplerObject, TEXT("address"), Desc.Sampler.Address))
				{
					return false;
				}
			}

			OutMaterialDesc.Textures.Add(Desc);
		}
	}

	OutMaterialDesc.ConstantBuffers.Sort([](
		const FRdcConstantBufferDesc& A,
		const FRdcConstantBufferDesc& B
	)
	{
		return A.Slot < B.Slot;
	});
	OutMaterialDesc.Buffers.Sort([](
		const FRdcBufferDataDesc& A,
		const FRdcBufferDataDesc& B
	)
	{
		return A.Slot < B.Slot;
	});
	OutMaterialDesc.Textures.Sort([](
		const FRdcTextureSlotDesc& A,
		const FRdcTextureSlotDesc& B
	)
	{
		return A.Slot < B.Slot;
	});

	if (!ReadShaderLayoutJson(
		OutMaterialDesc.LayoutJsonPath,
		OutMaterialDesc.Layout
	))
	{
		return false;
	}

	// 将 layout 中的 data texture 标记补到 TextureDesc 中
	TMap<int32, bool> DataTextureSlots;
	for (const FRdcLayoutTextureDesc& Texture : OutMaterialDesc.Layout.Textures)
	{
		DataTextureSlots.Add(Texture.Slot, Texture.bIsDataTexture);
	}
	for (FRdcTextureSlotDesc& Texture : OutMaterialDesc.Textures)
	{
		if (const bool* bIsDataTexture = DataTextureSlots.Find(Texture.Slot))
		{
			Texture.bIsDataTexture = *bIsDataTexture;
		}
	}

	UE_LOG(
		LogRdcExportReader,
		Log,
		TEXT("[RDC2UE][Reader] material eid=%d platform=%s mode=%s cb=%d textures=%d buffers=%d varyings=%d masked=%d discard=%d"),
		OutMaterialDesc.EventId,
		*RdcPlatformToString(OutMaterialDesc.Layout.Platform),
		*RdcMaterialModeToString(OutMaterialDesc.Layout.MaterialMode),
		OutMaterialDesc.ConstantBuffers.Num(),
		OutMaterialDesc.Textures.Num(),
		OutMaterialDesc.Buffers.Num(),
		OutMaterialDesc.Layout.Varyings.Num(),
		OutMaterialDesc.bMasked ? 1 : 0,
		OutMaterialDesc.Layout.Flags.bUsesDiscard ? 1 : 0
	);

	return true;
}
