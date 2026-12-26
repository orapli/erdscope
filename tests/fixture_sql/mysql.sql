-- MySQL dump 10.13  Distrib 8.4.0
/*!40101 SET NAMES utf8mb4 */;
DROP TABLE IF EXISTS `users`;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `users` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `email` varchar(255) COLLATE utf8mb4_general_ci NOT NULL DEFAULT '' COMMENT 'It''s the login; not \'public\' (unique)',
  `status` enum('active','on hold (admin)','it''s, gone') CHARACTER SET utf8mb4 NOT NULL DEFAULT 'active',
  `is_admin` tinyint(1) NOT NULL DEFAULT '0',
  `key` varchar(64) DEFAULT NULL,
  `updated_at` timestamp NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  `initial` char(1) GENERATED ALWAYS AS (left(`email`,1)) STORED,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_users_email` (`email`),
  KEY `idx_users_status` (`status`,`updated_at` DESC),
  KEY `idx_users_prefix` (`key`(10)),
  UNIQUE KEY `uk_users_lower` ((lower(`email`))),
  FULLTEXT KEY `ft_users` (`email`),
  CONSTRAINT `chk_users` CHECK ((`id` > 0))
) ENGINE=InnoDB AUTO_INCREMENT=42 DEFAULT CHARSET=utf8mb4 COMMENT='顧客アカウント; C:\\data';
LOCK TABLES `users` WRITE;
INSERT INTO `users` VALUES (1,'a@example.com;\n','active',0,'CREATE TABLE `fake` (id int);',NULL,NULL),(2,'b\'','active',1,NULL,NULL,NULL);
UNLOCK TABLES;
CREATE TABLE `profiles` (
  `user_id` bigint unsigned NOT NULL,
  `avatar` mediumblob,
  PRIMARY KEY (`user_id`),
  CONSTRAINT `fk_profiles_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE ON UPDATE SET NULL
) ENGINE=InnoDB;
DELIMITER ;;
CREATE TRIGGER `t` BEFORE INSERT ON `users` FOR EACH ROW BEGIN
  SET NEW.email = LOWER(NEW.email);
END ;;
DELIMITER ;
# phpMyAdmin adds the keys afterwards; this isn't a string
CREATE TABLE posts (
  id int(11) NOT NULL,
  user_id bigint(20) UNSIGNED NOT NULL,
  editor_id bigint unsigned,
  body longtext
);
ALTER TABLE posts
  ADD PRIMARY KEY (id),
  ADD UNIQUE KEY (user_id, id),
  ADD KEY editor (editor_id) USING BTREE,
  MODIFY id int(11) NOT NULL AUTO_INCREMENT COMMENT "post id",
  CHANGE body content longtext NOT NULL,
  ADD CONSTRAINT FOREIGN KEY (user_id) REFERENCES users (id),
  ADD CONSTRAINT fk_editor FOREIGN KEY (editor_id) REFERENCES users (id) ON DELETE SET NULL;
CREATE TABLE posts_archive LIKE posts;
