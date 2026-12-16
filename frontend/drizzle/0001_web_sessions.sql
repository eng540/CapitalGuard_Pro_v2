CREATE TABLE "web_sessions" (
	"id" varchar(36) PRIMARY KEY NOT NULL,
	"open_id" varchar(128) NOT NULL,
	"app_id" varchar(128) NOT NULL,
	"expires_at" timestamp with time zone NOT NULL
);
--> statement-breakpoint
ALTER TABLE "web_sessions" ADD CONSTRAINT "web_sessions_open_id_web_users_open_id_fk" FOREIGN KEY ("open_id") REFERENCES "public"."web_users"("open_id") ON DELETE cascade ON UPDATE no action;--> statement-breakpoint
CREATE INDEX "web_sessions_expiry_index" ON "web_sessions" USING btree ("expires_at");