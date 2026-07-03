// UE4.27 插件模块依赖配置。
// Copyright Epic Games, Inc. All Rights Reserved.

using UnrealBuildTool;

public class RDC2UEImporter : ModuleRules
{
	public RDC2UEImporter(ReadOnlyTargetRules Target) : base(Target) {

		PCHUsage = ModuleRules.PCHUsageMode.UseExplicitOrSharedPCHs;

		PublicDependencyModuleNames.AddRange(
			new string[]
			{
				"Core",
				"CoreUObject",
				"Engine"
			}
		);

		PrivateDependencyModuleNames.AddRange(
			new string[]
			{
				"Json",
				"JsonUtilities",
				"UnrealEd",
				"LevelEditor",
				"Slate",
				"SlateCore",
				"EditorStyle",
				"DesktopPlatform",
				"AssetTools",
				"AssetRegistry",
				"MeshDescription",
				"StaticMeshDescription"
			}
		);
	}
}
