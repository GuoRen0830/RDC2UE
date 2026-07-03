#pragma once

// 关卡 StaticMesh Actor 创建接口。

#include "CoreMinimal.h"
#include "RdcTypes.h"

class UWorld;
class UStaticMesh;
class AStaticMeshActor;

// ============================================================================
// 场景 Actor 生成器声明
// ============================================================================

class FRdcLevelSpawner
{
public:
	// 在关卡中生成 StaticMesh Actor。
	static AStaticMeshActor* SpawnStaticMeshActor(
		UWorld* World,
		UStaticMesh* StaticMesh,
		const FRdcStaticMeshBuildData& BuildData,
		const FString& OutlinerRootFolder
	);
};
