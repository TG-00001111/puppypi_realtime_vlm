import cv2
from ultralytics import YOLO
def real_time_yolov8_pose_detection():
    """
    使用YOLOv8-pose模型进行实时摄像头姿态检测。
    """
    # 1. 加载预训练的YOLOv8-pose模型
    # 这里我们使用最小的yolov8n-pose模型，因为它轻量级，适合实时推理。
    # 如果你训练了针对耳机的自定义YOLOv8-pose模型，请将路径替换为你的模型文件：
    # model = YOLO('path/to/your/custom_headphone_pose_model.pt')
    # model = YOLO('earphone_pose-600.pt') 
    #path=r"D:\yolov8n-pose.pt"
    model = YOLO('yolov8s.pt') 
    
    # 2. 初始化摄像头
    # 通常 '0' 代表默认摄像头，如果你的电脑有多个摄像头，可能需要尝试 '1', '2' 等。
    cap = cv2.VideoCapture(0)

    # 检查摄像头是否成功打开
    if not cap.isOpened():
        print("错误：无法打开摄像头。请检查摄像头连接或索引号。")
        return

    print("开始实时YOLOv8-pose检测。按 'q' 键退出。")

    while True:
        # 3. 读取摄像头帧
        ret, frame = cap.read()

        if not ret:
            print("错误：无法从摄像头读取帧。可能摄像头断开连接或流已结束。")
            break

        # 4. 对帧进行YOLOv8-pose推理
        # stream=True 可以在视频流中进行更高效的推理
        # conf=0.5 表示只显示置信度高于0.5的检测结果
        results = model.predict(source=frame, save=False, show=False, conf=0.5, stream=True)

        # 5. 在帧上绘制检测结果
        # ultralytics 的 results 对象自带 plot() 方法，可以方便地绘制边界框、标签和关键点
        # list(results) 是为了将 generator 转换为 list，方便操作
        for r in results:
            annotated_frame = r.plot() # plot() 方法返回绘制好结果的帧

        # 6. 显示处理后的帧
        cv2.imshow("YOLOv8 Pose Real-time Detection", annotated_frame)

        # 7. 按 'q' 键退出循环
        if cv2.waitKey(1) & 0xFF == ord('q'):
            break

    # 8. 释放资源
    cap.release()
    cv2.destroyAllWindows()
    print("检测结束。")

if __name__ == "__main__":
    real_time_yolov8_pose_detection()
