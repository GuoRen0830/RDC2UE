#pragma once

// 导出 JSON 与二进制文件读取接口。

#include "CoreMinimal.h"
#include "RdcTypes.h"

// ============================================================================
// 导出文件读取器声明
// ============================================================================

class FRdcExportReader
{
public:
	// 读取导出的 scene.json。
	static bool ReadSceneJson(
		const FString& ScenePath,
		FRdcSceneDesc& OutSceneDesc
	);

	// 读取单个 mesh 的 JSON 描述。
	static bool ReadMeshJson(
		const FString& MeshJsonPath,
		int32 EventId,
		FRdcMeshDesc& OutMeshDesc
	);

	// 读取单个 mesh 的二进制顶点数据。
	static bool ReadMeshBin(
		const FRdcMeshDesc& MeshDesc,
		FRdcMeshData& OutMeshData
	);

	// 读取单个材质描述 JSON。
	static bool ReadMaterialJson(
		const FString& MaterialJsonPath,
		int32 EventId,
		FRdcMaterialDesc& OutMaterialDesc
	);

	// 读取 converter 生成的 layout JSON。
	static bool ReadShaderLayoutJson(
		const FString& LayoutJsonPath,
		FRdcShaderLayoutDesc& OutLayoutDesc
	);
};
