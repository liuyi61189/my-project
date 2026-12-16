from django.db import migrations, models


class Migration(migrations.Migration):
    """AICase 增加 steps_frozen_meta（固化环境信息）。

    固化坐标是绝对坐标：Android 是设备像素、iOS 是逻辑点，换平台或换分辨率
    都不适用。记录固化时的 platform/screen/device，执行前校验不匹配就不走回放。
    """

    dependencies = [
        ('ui_automation', '0020_aiexecutionrecord_batch'),
    ]

    operations = [
        migrations.AddField(
            model_name='aicase',
            name='steps_frozen_meta',
            field=models.JSONField(
                null=True, blank=True, verbose_name='固化环境信息',
                help_text='固化坐标时的平台/屏幕分辨率/设备，用于回放前兼容性校验',
            ),
        ),
    ]
